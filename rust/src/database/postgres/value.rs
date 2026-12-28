//! Conversions between Python values and the Postgres SQL value
//! representations.
//!
//! Supports int / float / bool / str / bytes / None. Lists (for
//! `ANY($1)`-style queries) and richer types such as json, decimal and
//! timestamps are not yet supported.
//!
//! ## Parameters
//!
//! Statements are sent with [`tokio_postgres::Client::query_typed_raw`], which
//! parses, binds and executes in one round trip. The server doesn't describe
//! the parameters first, so each value picks its own type
//! ([`PgValue::pg_type`]). The choice follows how psycopg2 interpolates a
//! value into the query as a literal:
//!
//! | [`PgValue`] variant | Python type | Sent as                                 |
//! |---------------------|-------------|-----------------------------------------|
//! | `Null`              | `None`      | `NULL`, type left to the server         |
//! | `Bool`              | `bool`      | `BOOL`                                  |
//! | `Int`               | `int`       | `INT4` if it fits, otherwise `INT8`     |
//! | `Numeric`           | `float`,    | `NUMERIC`, its `str` in text format     |
//! |                     | `Decimal`   |                                         |
//! | `Text`              | `str`       | text format, type left to the server    |
//! | `Bytea`             | `bytes`     | `BYTEA`                                 |
//!
//! A parameter whose type is left to the server takes the type the query
//! needs, like a quoted literal. So a `str` can fill a `TEXT`, `JSONB` or
//! `TIMESTAMP` parameter, and the server parses it.
//! Such a parameter is sent as type `unknown`. Postgres treats that the same
//! as an unspecified type (OID 0).
//!
//! `INT4` is the type Postgres gives an integer literal that fits, and it
//! matters for functions. `pg_terminate_backend($1)` takes an `INT4`, and
//! Postgres won't cast an `INT8` down to it implicitly.
//!
//! psycopg2 writes a float into the query with `repr` and a `Decimal` with
//! `str`. Postgres gives a literal such as `1.5` the type `NUMERIC`. The type
//! decides which function overload a query gets, the type of arithmetic on
//! the value, and how it rounds when stored in an integer column. For example,
//! there is a `round(numeric, int)` but no `round(float8, int)`. So both are
//! sent as their `str`, typed `NUMERIC`. A float's `str` is the same as its
//! `repr`. `NUMERIC` accepts the `nan`, `inf` and `-inf` that Python prints.
//! Infinity needs Postgres 14.
//!
//! ## Rows
//!
//! Rows are decoded by the column type the server reports. The supported types
//! are `BOOL`, `INT2`, `INT4`, `INT8`, `FLOAT4`, `FLOAT8`, `NUMERIC`, `TEXT`,
//! `VARCHAR`, `NAME`, `BPCHAR` and `BYTEA`. A `NUMERIC` becomes a
//! `decimal.Decimal`, keeping its scale, as psycopg2 returns it.

use std::error::Error;
use std::fmt::Write;
use std::iter;

use bytes::{Buf, BytesMut};
use postgres_protocol::types::{bool_to_sql, bytea_to_sql, int4_to_sql, int8_to_sql, text_to_sql};
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::pybacked::{PyBackedBytes, PyBackedStr};
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBool, PyByteArray, PyBytes, PyFloat, PyInt, PyString, PyTuple, PyType};
use pyo3::{prelude::*, BoundObject};
use tokio_postgres::types::{to_sql_checked, Format, IsNull, ToSql, Type, WrongType};

/// Owned representation of a Python value that we can hand to [`tokio_postgres`]
/// as a [`ToSql`] parameter.
#[derive(Debug)]
pub enum PgValue {
    Null,
    Bool(bool),
    Int(i64),
    /// A `float` or `decimal.Decimal`, held as its `str`.
    Numeric(PyBackedStr),
    Text(PyBackedStr),
    Bytea(PyBackedBytes),
}

impl PgValue {
    /// Classify a Python object into a [`PgValue`], or error if its type isn't
    /// one we know how to send to Postgres.
    ///
    ///   * `bool` is classified as [`PgValue::Bool`], never [`PgValue::Int`],
    ///     even though Python's `bool` is a subclass of `int`.
    ///   * `int` must fit in an `i64`; a larger Python integer raises an
    ///     `OverflowError` here, since Postgres has no wider integer type in
    ///     this mapping.
    ///   * A type we don't recognise raises `TypeError`.
    pub fn from_py(obj: Bound<PyAny>) -> PyResult<Self> {
        if obj.is_none() {
            return Ok(PgValue::Null);
        }
        // `bool` must be checked before `int`, since in Python `bool` is a
        // subclass of `int` and would otherwise be caught by the `PyInt` arm.
        if let Ok(b) = obj.cast::<PyBool>() {
            return Ok(PgValue::Bool(b.is_true()));
        }
        if let Ok(i) = obj.cast::<PyInt>() {
            return Ok(PgValue::Int(i.extract::<i64>()?));
        }
        if let Ok(f) = obj.cast::<PyFloat>() {
            return Ok(PgValue::Numeric(f.str()?.try_into()?));
        }

        // The `cast_into` calls below are a bit awkward because we need to take
        // ownership of `obj`, so we need to use `cast_into` and then
        // `into_inner` to get the original `obj` back if the cast fails.
        let obj = match obj.cast_into::<PyString>() {
            Ok(s) => return Ok(PgValue::Text(s.try_into()?)),
            Err(err) => err.into_inner(),
        };

        let obj = match obj.cast_into::<PyBytes>() {
            Ok(s) => return Ok(PgValue::Bytea(s.into())),
            Err(err) => err.into_inner(),
        };

        let obj = match obj.cast_into::<PyByteArray>() {
            // Annoyingly, PyO3 needs to copy the contents of the byte array
            // into a Vec here, so this isn't as cheap as using `PyBytes`.
            Ok(s) => return Ok(PgValue::Bytea(s.into())),
            Err(err) => err.into_inner(),
        };

        if obj.is_instance(get_decimal_cls(obj.py())?)? {
            return Ok(PgValue::Numeric(obj.str()?.try_into()?));
        }

        Err(PyTypeError::new_err(format!(
            "unsupported parameter type for postgres: {}",
            obj.get_type().name()?,
        )))
    }

    /// The type to send this value as. See the module docs.
    pub fn pg_type(&self) -> Type {
        match self {
            PgValue::Null | PgValue::Text(_) => Type::UNKNOWN,
            PgValue::Bool(_) => Type::BOOL,
            PgValue::Int(i) if i32::try_from(*i).is_ok() => Type::INT4,
            PgValue::Int(_) => Type::INT8,
            PgValue::Numeric(_) => Type::NUMERIC,
            PgValue::Bytea(_) => Type::BYTEA,
        }
    }
}

// Lets PyO3 extract a `PgValue` directly from a Python argument, e.g. from a
// method that takes `Option<Vec<PgValue>>` as its parameter list.
impl<'a, 'py> FromPyObject<'a, 'py> for PgValue {
    type Error = PyErr;

    fn extract(obj: Borrowed<'a, 'py, PyAny>) -> Result<Self, Self::Error> {
        PgValue::from_py(obj.into_bound())
    }
}

/// Serialises a [`PgValue`] for the type [`PgValue::pg_type`] chose.
///
/// A `Text` value is sent in text format, which the server parses as whatever
/// type it inferred. A `Numeric` is also sent in text format. Every other
/// value is sent in binary format.
impl ToSql for PgValue {
    fn to_sql(
        &self,
        ty: &Type,
        buf: &mut BytesMut,
    ) -> Result<IsNull, Box<dyn Error + Sync + Send>> {
        match (self, ty) {
            (PgValue::Null, _) => Ok(IsNull::Yes),
            (&PgValue::Bool(v), &Type::BOOL) => {
                bool_to_sql(v, buf);
                Ok(IsNull::No)
            }
            (&PgValue::Int(i), &Type::INT4) => {
                let v = i
                    .try_into()
                    .map_err(|_| format!("integer {i} out of range for INT4"))?;
                int4_to_sql(v, buf);
                Ok(IsNull::No)
            }
            (&PgValue::Int(i), &Type::INT8) => {
                int8_to_sql(i, buf);
                Ok(IsNull::No)
            }
            (PgValue::Numeric(v), &Type::NUMERIC) | (PgValue::Text(v), &Type::UNKNOWN) => {
                // The text format of every type is its text representation,
                // which for a string is its UTF-8 bytes.
                text_to_sql(v, buf);
                Ok(IsNull::No)
            }
            (PgValue::Bytea(v), &Type::BYTEA) => {
                bytea_to_sql(v, buf);
                Ok(IsNull::No)
            }
            // `pg_type` never picks any other type for these values.
            (&PgValue::Bool(_), _) => Err(Box::new(WrongType::new::<bool>(ty.clone()))),
            (&PgValue::Int(_), _) => Err(Box::new(WrongType::new::<i64>(ty.clone()))),
            (&PgValue::Numeric(_) | &PgValue::Text(_), _) => {
                Err(Box::new(WrongType::new::<&str>(ty.clone())))
            }
            (&PgValue::Bytea(_), _) => Err(Box::new(WrongType::new::<&[u8]>(ty.clone()))),
        }
    }

    fn accepts(ty: &Type) -> bool {
        matches!(
            *ty,
            Type::UNKNOWN | Type::BOOL | Type::INT4 | Type::INT8 | Type::NUMERIC | Type::BYTEA
        )
    }

    fn encode_format(&self, _ty: &Type) -> Format {
        match self {
            PgValue::Text(_) | PgValue::Numeric(_) => Format::Text,
            _ => Format::Binary,
        }
    }

    to_sql_checked!();
}

/// Convert a Postgres row into a Python tuple, one element per column.
///
/// Each column is decoded via [`PythonPgFromSql`], so `NULL` becomes `None` and
/// every other supported type becomes its natural Python equivalent.
///
/// Raises `ValueError` (including the column index and its Postgres type) if a
/// column can't be decoded — e.g. its type isn't in [`PythonPgFromSql::accepts`]
/// or the wire bytes are malformed (such as non-UTF-8 data in a `TEXT` column).
pub fn pg_row_to_py<'py>(
    py: Python<'py>,
    row: &tokio_postgres::Row,
) -> PyResult<Bound<'py, PyTuple>> {
    let mut output_row = Vec::with_capacity(row.len());
    for idx in 0..row.len() {
        let obj: PythonPgFromSql = row.try_get(idx).map_err(|e| {
            PyValueError::new_err(format!(
                "failed to decode column {idx} (type {}): {e}",
                row.columns()[idx].type_()
            ))
        })?;
        output_row.push(obj.0);
    }

    PyTuple::new(py, output_row)
}

/// A decoded column value, ready to drop into a Python tuple. `None` represents
/// SQL `NULL`; otherwise it holds the corresponding Python object.
///
/// Decoding attaches to the Python interpreter to build the object. So this
/// must only run on a thread that already holds the GIL, and never on a tokio
/// runtime thread. It is private so that [`pg_row_to_py`], which takes a
/// `Python<'py>` token, is the only way to reach it.
///
/// Use [`pg_row_to_py`] directly.
struct PythonPgFromSql(pub Option<Py<PyAny>>);

impl<'a> tokio_postgres::types::FromSql<'a> for PythonPgFromSql {
    fn from_sql(ty: &Type, raw: &'a [u8]) -> Result<Self, Box<dyn Error + Sync + Send>> {
        // Decoding builds Python objects, so we need the GIL. `try_get` (our
        // only caller) already runs under it, so this attach is cheap. This
        // also only runs on the python thread and *not* the tokio runtime's
        // worker threads, so we don't need to blocking wait for the GIL.
        //
        // Ideally we'd assert that we already hold the GIL, but PyO3 doesn't
        // expose that.
        Python::attach(|py| Self::from_sql_with_py(py, ty, raw))
    }

    fn from_sql_null(_ty: &Type) -> Result<Self, Box<dyn Error + Sync + Send>> {
        Ok(PythonPgFromSql(None))
    }

    fn accepts(ty: &Type) -> bool {
        matches!(
            *ty,
            Type::BOOL
                | Type::INT2
                | Type::INT4
                | Type::INT8
                | Type::FLOAT4
                | Type::FLOAT8
                | Type::NUMERIC
                | Type::TEXT
                | Type::VARCHAR
                | Type::NAME
                | Type::BPCHAR
                | Type::BYTEA
        )
    }
}

/// Python's `decimal.Decimal` class, imported on first use.
fn get_decimal_cls(py: Python<'_>) -> PyResult<&Bound<'_, PyType>> {
    static DECIMAL_CLS: PyOnceLock<Py<PyType>> = PyOnceLock::new();
    DECIMAL_CLS.import(py, "decimal", "Decimal")
}

impl PythonPgFromSql {
    /// Decode a non-NULL column value into the matching Python object, given
    /// an already-held GIL token.
    fn from_sql_with_py(
        py: Python<'_>,
        ty: &Type,
        raw: &[u8],
    ) -> Result<Self, Box<dyn Error + Sync + Send>> {
        let obj = match *ty {
            Type::BOOL => {
                let b = postgres_protocol::types::bool_from_sql(raw)?;
                PyBool::new(py, b).into_any().unbind()
            }
            Type::INT2 => {
                let i = postgres_protocol::types::int2_from_sql(raw)?;
                PyInt::new(py, i).into_any().unbind()
            }
            Type::INT4 => {
                let i = postgres_protocol::types::int4_from_sql(raw)?;
                PyInt::new(py, i).into_any().unbind()
            }
            Type::INT8 => {
                let i = postgres_protocol::types::int8_from_sql(raw)?;
                PyInt::new(py, i).into_any().unbind()
            }
            Type::FLOAT4 => {
                let f = postgres_protocol::types::float4_from_sql(raw)?;
                PyFloat::new(py, f.into()).into_any().unbind()
            }
            Type::FLOAT8 => {
                let f = postgres_protocol::types::float8_from_sql(raw)?;
                PyFloat::new(py, f).into_any().unbind()
            }
            Type::NUMERIC => {
                let s = numeric_to_string(raw)?;
                get_decimal_cls(py)?.call1((s,))?.unbind()
            }
            Type::TEXT | Type::VARCHAR | Type::NAME | Type::BPCHAR => {
                // Note: PyString::from_bytes expects UTF-8, and
                // postgres_protocol::types::text_from_sql demonstrates that the
                // wire bytes are indeed UTF-8, so this should be safe.
                PyString::from_bytes(py, raw)?.into_any().unbind()
            }
            Type::BYTEA => PyBytes::new(py, raw).into_any().unbind(),
            _ => {
                // This should never happen, unless the `accepts` method is out
                // of sync.
                return Err(format!("unsupported column type for postgres: {ty}").into());
            }
        };

        Ok(PythonPgFromSql(Some(obj)))
    }
}

/// Convert a `NUMERIC` from binary format to a string that can be passed to the
/// `Decimal` constructor.
///
/// The binary format is not in the Postgres docs. `numeric_send` in
/// `src/backend/utils/adt/numeric.c` defines it. It is four big-endian 16-bit
/// fields, then `ndigits` groups of 16 bits each. A group holds 4 decimal
/// digits as a number from 0 to 9999. Postgres calls these groups digits.
///
/// * `ndigits`: the number of groups.
/// * `weight`: the group at index `k` is worth `group * 10000^(weight - k)`.
///   Groups that aren't sent are zero.
/// * `sign`: positive, negative, NaN or ±infinity.
/// * `dscale`: the number of decimal digits after the point.
///
/// The weight gives the position of the first group relative to the decimal
/// point. If it is zero or more, the first group is to the left of the point.
/// If it is negative, the first group is to the right. Zero groups on either
/// side aren't sent, e.g. `10000` has `weight=1` and `groups=[1]`.
///
/// Some examples:
///
/// * 1.5: weight=0, groups=[1, 5000], dscale=1
/// * 0.0001: weight=-1, groups=[1], dscale=4
/// * 0.00001: weight=-2, groups=[1000], dscale=5
/// * 12345: weight=1, groups=[1, 2345], dscale=0
/// * 1.2345: weight=0, groups=[1, 2345], dscale=4
fn numeric_to_string(mut raw: &[u8]) -> Result<String, Box<dyn Error + Sync + Send>> {
    let ndigits = usize::from(raw.try_get_u16()?);
    let weight = i32::from(raw.try_get_i16()?);
    let sign = raw.try_get_u16()?;
    let dscale = usize::from(raw.try_get_u16()?);

    if raw.len() != 2 * ndigits {
        return Err(format!(
            "invalid NUMERIC length: expected {ndigits} groups, got {} bytes",
            raw.len()
        )
        .into());
    }

    // The number of integer groups is based on the weight. If the weight is
    // negative we still write a single zero before the decimal point.
    let num_integer_groups = weight.max(0) as usize + 1;

    // We need space for the sign, the decimal point, and up to 4 characters
    // per integer group. After the point we write whole 4-character groups
    // before cutting back to `dscale`.
    let capacity = 2 + 4 * num_integer_groups + dscale.next_multiple_of(4);
    let mut out = String::with_capacity(capacity);

    match sign {
        0x0000 => {}
        0x4000 => out.push('-'),
        0xC000 => return Ok("NaN".to_string()),
        0xD000 => return Ok("Infinity".to_string()),
        0xF000 => return Ok("-Infinity".to_string()),
        _ => return Err(format!("invalid NUMERIC sign {sign:#06x}").into()),
    }

    // Split the raw bytes into integer and fractional part
    let splitting_index = if weight >= 0 {
        (num_integer_groups * 2).min(raw.len())
    } else {
        0
    };

    let (mut integer_groups, mut fractional_groups) = raw.split_at(splitting_index);

    // We might need to add padding groups either side of the decimal point,
    // e.g. 100000000 or 0.000001 both have ndigits=1.
    let padding_integer = num_integer_groups.saturating_sub(integer_groups.len() / 2);
    let padding_fractional = (-(weight + 1)).max(0) as usize;

    // Helper method to write an integer group, stripping any leading zeros for
    // the first group we write.
    let mut first = true;
    let mut write_int = |group: u16| {
        if first {
            write!(out, "{}", group)?;
            first = false;
        } else {
            write!(out, "{:04}", group)?;
        }
        Ok::<_, std::fmt::Error>(())
    };

    // Write the integer groups, followed by any necessary padding.
    while let Ok(group) = integer_groups.try_get_u16() {
        if group >= 10000 {
            return Err(format!("invalid NUMERIC group {group}").into());
        }

        write_int(group)?;
    }
    for _ in 0..padding_integer {
        write_int(0)?;
    }

    // The fractional part is `dscale` characters long. Write the padding and
    // the fractional groups, then pad or truncate to that length.
    if dscale > 0 {
        out.push('.');
        let start = out.len();

        out.extend(iter::repeat_n("0000", padding_fractional));
        while let Ok(group) = fractional_groups.try_get_u16() {
            if group >= 10000 {
                return Err(format!("invalid NUMERIC group {group}").into());
            }

            write!(out, "{group:04}")?;
        }

        // Trailing zero groups aren't sent, e.g. 1.50000000 has
        // groups=[1, 5000] and dscale=8. And the last group may need cutting
        // short, e.g. 1.5 has dscale=1 but we will have written 1.5000.
        let written = out.len() - start;
        out.extend(iter::repeat_n('0', dscale.saturating_sub(written)));
        out.truncate(start + dscale);
    }

    Ok(out)
}

#[cfg(test)]
mod tests {
    //! These tests exercise the value mapping in isolation — no live Postgres
    //! server is needed. The `to_sql` / `from_sql` halves both operate on raw
    //! byte buffers, so we can drive them directly with hand-built buffers and
    //! a chosen column [`Type`], and the `from_py` classifier just needs a GIL.

    use pyo3::IntoPyObjectExt;

    use super::*;

    /// Encode `value` for column type `ty`, returning the wire bytes and the
    /// `IsNull` flag. Panics on a `ToSql` error so callers can assert on the
    /// happy path concisely.
    fn encode(value: &PgValue, ty: &Type) -> (Vec<u8>, bool) {
        let mut buf = BytesMut::new();
        let is_null = value.to_sql(ty, &mut buf).expect("encoding should succeed");
        (buf.to_vec(), matches!(is_null, IsNull::Yes))
    }

    /// Like [`encode`], but surfaces the `ToSql` result so a test can assert on
    /// the error path (e.g. an out-of-range integer).
    fn encode_result(value: &PgValue, ty: &Type) -> Result<(), Box<dyn Error + Sync + Send>> {
        let mut buf = BytesMut::new();
        value.to_sql(ty, &mut buf).map(|_| ())
    }

    /// Build a [`PgValue::Text`] from a Rust string. The variant is backed by a
    /// Python `str`, so this needs an attached interpreter.
    fn text(py: Python<'_>, s: &str) -> PgValue {
        PgValue::Text(PyString::new(py, s).try_into().unwrap())
    }

    /// Build a [`PgValue::Bytea`] from a Rust byte slice. As with [`text`], the
    /// variant is backed by a Python `bytes`.
    fn bytea(py: Python<'_>, b: &[u8]) -> PgValue {
        PgValue::Bytea(PyBytes::new(py, b).into())
    }

    #[test]
    fn from_py_classifies_supported_types() {
        Python::initialize();
        Python::attach(|py| {
            // `None` -> NULL.
            assert!(matches!(
                PgValue::from_py(py.None().into_bound(py)).unwrap(),
                PgValue::Null
            ));

            // `bool` must win over `int` (it is an `int` subclass in Python).
            assert!(matches!(
                PgValue::from_py(true.into_bound_py_any(py).unwrap()).unwrap(),
                PgValue::Bool(true)
            ));

            assert!(matches!(
                PgValue::from_py(7i64.into_bound_py_any(py).unwrap()).unwrap(),
                PgValue::Int(7)
            ));

            match PgValue::from_py(1.5f64.into_bound_py_any(py).unwrap()).unwrap() {
                PgValue::Numeric(s) => assert_eq!(&*s, "1.5"),
                other => panic!("expected Numeric, got {other:?}"),
            }

            match PgValue::from_py("hello".into_bound_py_any(py).unwrap()).unwrap() {
                PgValue::Text(s) => assert_eq!(&*s, "hello"),
                other => panic!("expected Text, got {other:?}"),
            }

            match PgValue::from_py(PyBytes::new(py, b"\x00\xff").into_any()).unwrap() {
                PgValue::Bytea(b) => assert_eq!(&*b, b"\x00\xff"),
                other => panic!("expected Bytea, got {other:?}"),
            }
        });
    }

    #[test]
    fn numeric_values_are_sent_as_their_str() {
        // A `float` or `Decimal` goes in text format as a `NUMERIC`, written
        // as Python prints it.
        Python::initialize();
        Python::attach(|py| {
            let decimal = py.import("decimal").unwrap().getattr("Decimal").unwrap();
            let cases = [
                (1.0.into_bound_py_any(py).unwrap(), "1.0"),
                (1e16.into_bound_py_any(py).unwrap(), "1e+16"),
                (1e-5.into_bound_py_any(py).unwrap(), "1e-05"),
                (f64::NAN.into_bound_py_any(py).unwrap(), "nan"),
                (f64::NEG_INFINITY.into_bound_py_any(py).unwrap(), "-inf"),
                (decimal.call1(("1.50",)).unwrap(), "1.50"),
            ];
            for (obj, expected) in cases {
                let value = PgValue::from_py(obj).unwrap();
                assert_eq!(value.pg_type(), Type::NUMERIC);
                assert_eq!(encode(&value, &Type::NUMERIC).0, expected.as_bytes());
                assert!(matches!(value.encode_format(&Type::NUMERIC), Format::Text));
            }
        });
    }

    #[test]
    fn from_py_extracts_via_frompyobject() {
        // Check that extracting a `PgValue` from a Python object (the
        // `FromPyObject` path) forwards to `from_py`.
        Python::initialize();
        Python::attach(|py| {
            let obj = 7i64.into_pyobject(py).unwrap().into_any();
            assert!(matches!(obj.extract::<PgValue>().unwrap(), PgValue::Int(7)));
        });
    }

    #[test]
    fn from_py_rejects_unsupported_type() {
        Python::initialize();
        Python::attach(|py| {
            // A list is not a scalar we know how to bind.
            let list = pyo3::types::PyList::new(py, [1, 2, 3]).unwrap();
            let err = PgValue::from_py(list.into_any()).unwrap_err();
            assert!(err.is_instance_of::<PyTypeError>(py));
            // The message should name the offending type.
            assert!(err.to_string().contains("list"), "got: {err}");
        });
    }

    #[test]
    fn each_value_picks_its_type() {
        Python::initialize();
        Python::attach(|py| {
            assert_eq!(PgValue::Null.pg_type(), Type::UNKNOWN);
            assert_eq!(text(py, "x").pg_type(), Type::UNKNOWN);
            assert_eq!(PgValue::Bool(true).pg_type(), Type::BOOL);
            assert_eq!(bytea(py, b"x").pg_type(), Type::BYTEA);

            // An integer is an `INT4` while it fits, like a Postgres literal.
            assert_eq!(PgValue::Int(i32::MAX as i64).pg_type(), Type::INT4);
            assert_eq!(PgValue::Int(i32::MIN as i64).pg_type(), Type::INT4);
            assert_eq!(PgValue::Int(i32::MAX as i64 + 1).pg_type(), Type::INT8);
            assert_eq!(PgValue::Int(i32::MIN as i64 - 1).pg_type(), Type::INT8);
        });
    }

    #[test]
    fn to_sql_encodes_each_type_for_its_column() {
        // NULL is encoded as "no bytes, IsNull::Yes" regardless of column type.
        let (bytes, is_null) = encode(&PgValue::Null, &Type::INT4);
        assert!(is_null);
        assert!(bytes.is_empty());

        // Integers are width-specific: the same `Int` encodes to 4 or 8 bytes
        // depending on the column type.
        assert_eq!(encode(&PgValue::Int(1), &Type::INT4).0, 1i32.to_be_bytes());
        assert_eq!(encode(&PgValue::Int(1), &Type::INT8).0, 1i64.to_be_bytes());

        assert_eq!(encode(&PgValue::Bool(true), &Type::BOOL).0, vec![1]);
        assert_eq!(encode(&PgValue::Bool(false), &Type::BOOL).0, vec![0]);

        Python::initialize();
        Python::attach(|py| {
            // A string goes in text format, so the server can parse it as
            // whatever type it inferred.
            let hi = text(py, "hi");
            assert_eq!(encode(&hi, &Type::UNKNOWN).0, b"hi".to_vec());
            assert!(matches!(hi.encode_format(&Type::UNKNOWN), Format::Text));
            assert_eq!(encode(&bytea(py, b"\x01\x02"), &Type::BYTEA).0, vec![1, 2]);
        });
    }

    #[test]
    fn to_sql_rejects_mismatched_column_type() {
        // A value whose type doesn't match the column is a `WrongType` error
        // rather than a silent reinterpretation. Hit a few distinct arms.
        Python::initialize();
        Python::attach(|py| {
            let cases: &[(PgValue, Type)] = &[
                (PgValue::Int(1), Type::TEXT),
                (text(py, "x"), Type::INT4),
                (bytea(py, b"x"), Type::TEXT),
                (PgValue::Bool(true), Type::INT4),
                (
                    PgValue::from_py(1.0.into_bound_py_any(py).unwrap()).unwrap(),
                    Type::INT8,
                ),
            ];
            for (value, ty) in cases {
                let mut buf = BytesMut::new();
                assert!(
                    value.to_sql(ty, &mut buf).is_err(),
                    "expected {value:?} -> {ty} to be rejected"
                );
            }
        });
    }

    #[test]
    fn to_sql_integer_width_boundaries() {
        // Boundary values for each width encode; one step past the boundary is
        // rejected by the `try_into` guards (INT8 spans all of i64, so there is
        // nothing out of range for it).
        assert!(encode_result(&PgValue::Int(i32::MAX as i64), &Type::INT4).is_ok());
        assert!(encode_result(&PgValue::Int(i32::MIN as i64), &Type::INT4).is_ok());
        assert!(encode_result(&PgValue::Int(i32::MAX as i64 + 1), &Type::INT4).is_err());
        assert!(encode_result(&PgValue::Int(i32::MIN as i64 - 1), &Type::INT4).is_err());

        assert_eq!(
            encode(&PgValue::Int(i64::MAX), &Type::INT8).0,
            i64::MAX.to_be_bytes()
        );
        assert_eq!(
            encode(&PgValue::Int(i64::MIN), &Type::INT8).0,
            i64::MIN.to_be_bytes()
        );
    }

    #[test]
    fn decode_accepts_the_supported_column_types() {
        // The decode side must accept exactly the supported column types and
        // reject everything else. A drift between `accepts` and the `match`
        // arms would surface here.
        for ty in [
            Type::BOOL,
            Type::INT2,
            Type::INT4,
            Type::INT8,
            Type::FLOAT4,
            Type::FLOAT8,
            Type::NUMERIC,
            Type::TEXT,
            Type::VARCHAR,
            Type::NAME,
            Type::BPCHAR,
            Type::BYTEA,
        ] {
            assert!(
                <PythonPgFromSql as tokio_postgres::types::FromSql>::accepts(&ty),
                "FromSql should accept {ty}"
            );
        }

        for ty in [Type::JSON, Type::TIMESTAMPTZ, Type::UUID] {
            assert!(
                !<PythonPgFromSql as tokio_postgres::types::FromSql>::accepts(&ty),
                "FromSql should reject {ty}"
            );
        }
    }

    #[test]
    fn from_sql_decodes_into_python_objects() {
        use tokio_postgres::types::FromSql;

        Python::initialize();
        Python::attach(|py| {
            // Each supported type round-trips from its wire bytes to the
            // matching Python object. This mirrors the encode test's type list.
            let int2 = PythonPgFromSql::from_sql(&Type::INT2, &7i16.to_be_bytes()).unwrap();
            assert_eq!(int2.0.unwrap().extract::<i64>(py).unwrap(), 7);

            let int4 = PythonPgFromSql::from_sql(&Type::INT4, &42i32.to_be_bytes()).unwrap();
            assert_eq!(int4.0.unwrap().extract::<i64>(py).unwrap(), 42);

            // A wide INT8 that wouldn't fit in INT4, to prove the width is honoured.
            let big = i64::MAX - 1;
            let int8 = PythonPgFromSql::from_sql(&Type::INT8, &big.to_be_bytes()).unwrap();
            assert_eq!(int8.0.unwrap().extract::<i64>(py).unwrap(), big);

            // FLOAT4 decodes via an f32, then widens to a Python float.
            let f4 = PythonPgFromSql::from_sql(&Type::FLOAT4, &1.5f32.to_be_bytes()).unwrap();
            assert_eq!(f4.0.unwrap().extract::<f64>(py).unwrap(), 1.5);

            let f8 = PythonPgFromSql::from_sql(&Type::FLOAT8, &2.5f64.to_be_bytes()).unwrap();
            assert_eq!(f8.0.unwrap().extract::<f64>(py).unwrap(), 2.5);

            let b = PythonPgFromSql::from_sql(&Type::BOOL, &[1]).unwrap();
            assert!(b.0.unwrap().extract::<bool>(py).unwrap());

            let text = PythonPgFromSql::from_sql(&Type::TEXT, b"hi").unwrap();
            assert_eq!(text.0.unwrap().extract::<String>(py).unwrap(), "hi");

            // BYTEA passes raw bytes through unchanged, including NULs and
            // non-UTF-8 data — the natural inverse of the encode test.
            let bytea = PythonPgFromSql::from_sql(&Type::BYTEA, b"\x00\xff").unwrap();
            assert_eq!(
                bytea.0.unwrap().extract::<Vec<u8>>(py).unwrap(),
                b"\x00\xff"
            );

            // NUMERIC decodes to a `decimal.Decimal` that keeps its scale.
            let numeric =
                PythonPgFromSql::from_sql(&Type::NUMERIC, &numeric(2, 0, 0, 2, &[1, 5000]))
                    .unwrap()
                    .0
                    .unwrap();
            let numeric = numeric.bind(py);
            assert_eq!(numeric.get_type().name().unwrap(), "Decimal");
            assert_eq!(numeric.str().unwrap().to_string(), "1.50");

            // A SQL NULL decodes to `None` via `from_sql_null`.
            let null = PythonPgFromSql::from_sql_null(&Type::INT4).unwrap();
            assert!(null.0.is_none());
        });
    }

    #[test]
    fn from_sql_rejects_unsupported_column_type() {
        use tokio_postgres::types::FromSql;

        // The `_ =>` arm in `from_sql_with_py` guards against `accepts` drifting
        // out of sync; decoding an unsupported type is an error, not a panic.
        Python::initialize();
        Python::attach(|_py| {
            assert!(PythonPgFromSql::from_sql(&Type::JSON, b"{}").is_err());
        });
    }

    #[test]
    fn from_sql_rejects_non_utf8_text() {
        use tokio_postgres::types::FromSql;

        // TEXT decode goes through `PyString::from_bytes`, which validates
        // UTF-8: malformed bytes surface as an error rather than a panic.
        Python::initialize();
        Python::attach(|_py| {
            assert!(PythonPgFromSql::from_sql(&Type::TEXT, b"\xff\xfe").is_err());
        });
    }

    /// Build a `NUMERIC` in binary format from its header fields and groups.
    fn numeric(ndigits: u16, weight: i16, sign: u16, dscale: u16, groups: &[u16]) -> Vec<u8> {
        let mut raw = Vec::new();
        raw.extend(ndigits.to_be_bytes());
        raw.extend(weight.to_be_bytes());
        raw.extend(sign.to_be_bytes());
        raw.extend(dscale.to_be_bytes());
        for g in groups {
            raw.extend(g.to_be_bytes());
        }
        raw
    }

    #[test]
    fn numeric_to_string_matches_postgres_output() {
        // The headers and groups are what `numeric_send` returned for each
        // value on Postgres 14.
        let cases: &[(Vec<u8>, &str)] = &[
            (numeric(2, 0, 0x0000, 2, &[1, 5000]), "1.50"),
            (numeric(1, -1, 0x0000, 4, &[1]), "0.0001"),
            (numeric(1, -2, 0x0000, 8, &[1]), "0.00000001"),
            (numeric(1, -2, 0x0000, 10, &[1000]), "0.0000100000"),
            (numeric(2, 0, 0x0000, 8, &[1, 5000]), "1.50000000"),
            (numeric(3, 1, 0x0000, 3, &[1, 2345, 6780]), "12345.678"),
            (numeric(3, 1, 0x4000, 3, &[1, 2345, 6780]), "-12345.678"),
            (numeric(1, -1, 0x4000, 1, &[5000]), "-0.5"),
            (numeric(1, 5, 0x0000, 0, &[1]), "100000000000000000000"),
            (numeric(0, 0, 0x0000, 0, &[]), "0"),
            (numeric(0, 0, 0x0000, 2, &[]), "0.00"),
            (numeric(0, 0, 0xC000, 0, &[]), "NaN"),
            (numeric(0, 0, 0xD000, 32, &[]), "Infinity"),
            (numeric(0, 0, 0xF000, 32, &[]), "-Infinity"),
        ];
        for (raw, expected) in cases {
            assert_eq!(numeric_to_string(raw).unwrap(), *expected);
        }
    }

    #[test]
    fn numeric_to_string_rejects_malformed_input() {
        // Shorter than the header.
        assert!(numeric_to_string(&[0, 1, 0]).is_err());
        // Fewer groups than `ndigits` says.
        assert!(numeric_to_string(&numeric(2, 0, 0, 0, &[1])).is_err());
        // Bytes after the last group.
        assert!(numeric_to_string(&numeric(1, 0, 0, 0, &[1, 2])).is_err());
        // A single byte after the last group.
        let mut odd = numeric(1, 0, 0, 0, &[1]);
        odd.push(0);
        assert!(numeric_to_string(&odd).is_err());
        // An unknown sign.
        assert!(numeric_to_string(&numeric(0, 0, 0x1234, 0, &[])).is_err());

        // Includes groups that are too large
        assert!(numeric_to_string(&numeric(1, 0, 0, 0, &[10000])).is_err());
        assert!(numeric_to_string(&numeric(2, 0, 0, 4, &[1, 10000])).is_err());
    }
}
