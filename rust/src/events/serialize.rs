/*
 * This file is licensed under the Affero General Public License (AGPL) version 3.
 *
 * Copyright (C) 2026 Element Creations Ltd
 *
 * This program is free software: you can redistribute it and/or modify
 * it under the terms of the GNU Affero General Public License as
 * published by the Free Software Foundation, either version 3 of the
 * License, or (at your option) any later version.
 *
 * See the GNU Affero General Public License for more details:
 * <https://www.gnu.org/licenses/agpl-3.0.html>.
 */

//! The synchronous core of client event serialization.
//!
//! This module turns events from their internal/federation shape into the JSON
//! shape sent to clients: applying the requested [`EventFormat`], folding in
//! redactions, module-callback unsigned additions, bundled aggregations
//! (references, edits and thread summaries) and field filtering.
//!
//! It operates purely on already-fetched data — all DB/IO (fetching redactions,
//! running module callbacks, resolving the admin/MSC4354 config) is performed
//! up front by the Python caller and passed in.
//!
//! The entry point is [`serialize_events`], which reads the Python inputs (the
//! redaction map, bundled aggregations and module-callback additions) once per
//! batch and then serializes each event — recursing entirely in Rust into
//! redactions and bundled aggregations via [`serialize_event`].

use std::collections::HashMap;

use pyo3::{
    exceptions::{PyTypeError, PyValueError},
    pyclass, pyfunction, pymethods,
    types::{PyAnyMethods, PyDict, PyDictMethods},
    Bound, PyAny, PyResult, Python,
};
use pythonize::{depythonize, pythonize};
use serde_json::{Map, Value};

use crate::{
    events::{
        constants::{
            event_field::{self, CONTENT, EVENT_ID, ROOM_ID, SENDER, UNSIGNED},
            event_type::{M_ROOM_CREATE, M_ROOM_REDACTION},
            redaction_field::REDACTS,
            relation_type, unsigned_field,
        },
        json_object::JsonObject,
        relations::BundledAggregations,
        Event,
    },
    types::Requester,
};

/// The top-level `user_id` field copied from `sender` by the v1 client format.
const USER_ID: &str = "user_id";

/// Keys dropped by the v2 client event format.
const V2_DROP_KEYS: [&str; 7] = [
    event_field::AUTH_EVENTS,
    event_field::PREV_EVENTS,
    event_field::HASHES,
    event_field::SIGNATURES,
    event_field::DEPTH,
    event_field::ORIGIN,
    event_field::PREV_STATE,
];

/// Keys copied from `unsigned` to the top level by the v1 client event format.
const V1_COPY_KEYS: [&str; 6] = [
    unsigned_field::AGE,
    unsigned_field::REDACTED_BECAUSE,
    unsigned_field::REPLACES_STATE,
    unsigned_field::PREV_CONTENT,
    unsigned_field::INVITE_ROOM_STATE,
    unsigned_field::KNOCK_ROOM_STATE,
];

/// The format used to convert an event from its federation shape to the shape
/// sent to clients.
#[pyclass(eq, eq_int, frozen, from_py_object)]
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum EventFormat {
    /// Return the event dict unchanged (federation format).
    Raw,
    /// The legacy `/events`-style client format.
    ClientV1,
    /// The `/sync`-style client format.
    ClientV2,
    /// Like `ClientV2`, but also strips `room_id`.
    ClientV2WithoutRoomId,
}

/// Configuration for serializing an event for clients.
///
/// The output shape is chosen by [`EventFormat`]. The field `requester`, when
/// set, controls whether sender-only fields (such as the transaction ID) are
/// included.
#[pyclass(frozen, skip_from_py_object, get_all)]
#[derive(Clone)]
pub struct SerializeEventConfig {
    /// Whether to apply the client event format transform (v1/v2/raw). When
    /// `false`, the federation-format PDU event is returned as-is.
    ///
    /// FIXME: Can we remove this and rely on [`Self::event_format`]?
    as_client_event: bool,
    /// Which client event format variant to apply (only used when
    /// `as_client_event` is `true`).
    event_format: EventFormat,
    /// The entity requesting the event. Used to gate sender-only fields such as
    /// `transaction_id` and `delay_id`.
    requester: Option<Requester>,
    /// If set, only include these field paths in the output. An empty list or
    /// `None` returns all fields.
    ///
    /// The fields can be "dotted" fields, e.g. `content.body`.
    event_field_allowlist: Option<Vec<String>>,
    /// Whether to include `invite_room_state` / `knock_room_state` in
    /// `unsigned`. These are stripped by default and only included for specific
    /// endpoints (e.g. `/sync` invite/knock handling).
    include_stripped_room_state: bool,
    /// When `true`, add server-admin-only metadata to `unsigned`
    /// (`io.element.synapse.soft_failed`,
    /// `io.element.synapse.policy_server_spammy`).
    include_admin_metadata: bool,
    /// Whether MSC4354 (sticky events) is enabled. When `true`, the remaining
    /// stickiness TTL is computed and added to `unsigned`.
    msc4354_enabled: bool,
}

#[pymethods]
impl SerializeEventConfig {
    #[new]
    #[allow(clippy::too_many_arguments)]
    fn new(
        as_client_event: bool,
        event_format: EventFormat,
        requester: Option<Bound<'_, Requester>>,
        event_field_allowlist: Option<Vec<String>>,
        include_stripped_room_state: bool,
        include_admin_metadata: bool,
        msc4354_enabled: bool,
    ) -> PyResult<Self> {
        let requester = requester.map(|r| r.get().clone());

        Ok(Self {
            as_client_event,
            event_format,
            requester,
            event_field_allowlist,
            include_stripped_room_state,
            include_admin_metadata,
            msc4354_enabled,
        })
    }
}

/// Serialisation-time filters on events.
#[pyclass(frozen, skip_from_py_object, get_all)]
#[derive(Clone, Copy, PartialEq, Eq, Debug, Default)]
pub struct SerializeEventFilter {
    /// Only serialise events that are sticky and haven't expired.
    /// When set, all serialised events are guaranteed to have a `unsigned.sticky_duration_remaining_ms` field
    /// (and the field will have a positive value).
    sticky_only: bool,
}

#[pymethods]
impl SerializeEventFilter {
    #[new]
    #[pyo3(signature = (*, sticky_only = false))]
    fn new(sticky_only: bool) -> Self {
        Self { sticky_only }
    }
}

/// Synchronously serialize a batch of events for clients.
///
/// `events` is a list of `(event, membership)` pairs, where `event` is a
/// `FilteredEvent.event` and `membership` the corresponding
/// `FilteredEvent.membership`. All DB/IO must already have been performed by the
/// Python caller: `redaction_map` maps redaction event IDs to events,
/// `unsigned_additions` maps event IDs to module-callback unsigned fields, and
/// `bundle_aggregations` maps event IDs to their bundled aggregations.
///
/// These three maps are shared across the whole batch, so they are read out of
/// Python once and then reused for every event.
///
/// # Filtering
///
/// If a filter is supplied, this function can return `None` in the place of events that are filtered out.
/// Otherwise, this function never returns `None` elements.
///
/// (We don't just omit events so that they can still be lined up with the input events, which the caller relies
/// upon at the time of writing.)
#[pyfunction]
#[allow(clippy::too_many_arguments)]
#[pyo3(signature = (
    events,
    time_now_ms,
    config,
    *,
    bundle_aggregations = None,
    redaction_map = None,
    unsigned_additions = None,
    filter = None,
))]
pub fn serialize_events<'py>(
    py: Python<'py>,
    events: Vec<(Bound<'py, Event>, Option<String>)>,
    time_now_ms: i64,
    config: &SerializeEventConfig,
    bundle_aggregations: Option<HashMap<String, Bound<'py, BundledAggregations>>>,
    redaction_map: Option<HashMap<String, Bound<'py, Event>>>,
    unsigned_additions: Option<HashMap<String, JsonObject>>,
    filter: Option<&SerializeEventFilter>,
) -> PyResult<Vec<Option<Bound<'py, PyAny>>>> {
    let redaction_map = redaction_map.unwrap_or_default();
    let unsigned_additions = unsigned_additions.unwrap_or_default();

    events
        .iter()
        .map(|(event, membership)| {
            let serialized = serialize_event(
                py,
                event.get(),
                time_now_ms,
                config,
                membership.as_deref(),
                bundle_aggregations.as_ref(),
                &redaction_map,
                &unsigned_additions,
                filter,
            )?;
            Ok(serialized.map(|serialized| serialized.into_any()))
        })
        .collect()
}

/// The recursive core: serialize a single event, fold in its redaction,
/// module-callback additions and field filtering, then recurse into any
/// bundled aggregations.
///
/// # Filtering
///
/// If a filter is supplied, this function can return `None` if the event is to be filtered out.
/// Otherwise, this function never returns `None`.
#[allow(clippy::too_many_arguments)]
fn serialize_event<'py>(
    py: Python<'py>,
    event: &Event,
    time_now_ms: i64,
    config: &SerializeEventConfig,
    membership: Option<&str>,
    bundle_aggregations: Option<&HashMap<String, Bound<'_, BundledAggregations>>>,
    redaction_map: &HashMap<String, Bound<'_, Event>>,
    unsigned_additions: &HashMap<String, JsonObject>,
    filter: Option<&SerializeEventFilter>,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    let Some(mut serialized) =
        serialize_event_value(py, event, time_now_ms, config, membership, filter)?
    else {
        // Event was filtered out
        return Ok(None);
    };

    // If the event was redacted, include the (pre-fetched) redaction event in
    // the serialized event's unsigned section.
    if let Some(redacted_by) = event.internal_metadata.redacted_by()? {
        let unsigned = unsigned_mut(py, &serialized)?;
        unsigned.set_item(unsigned_field::REDACTED_BY, redacted_by.as_str())?;

        if let Some(redaction_event) = redaction_map.get(&redacted_by) {
            let serialized_redaction = serialize_event_value(
                py,
                redaction_event.get(),
                time_now_ms,
                config,
                None,
                None,
            )?
            .expect("no filter supplied, so the event is never filtered out");
            let unsigned = unsigned_mut(py, &serialized)?;
            unsigned.set_item(unsigned_field::REDACTED_BECAUSE, &serialized_redaction)?;
            // The v1 client format (apply_event_format) copies redacted_because
            // up to the top level, but since we add it after that runs, do it
            // here too.
            if config.as_client_event && config.event_format == EventFormat::ClientV1 {
                serialized.set_item(unsigned_field::REDACTED_BECAUSE, &serialized_redaction)?;
            }
        }
    }

    // Merge in the module-callback additions. Start from a copy of the additions
    // and overlay the event's own unsigned on top, so modules can't clobber
    // existing fields.
    if let Some(adds) = unsigned_additions.get(event.event_id()) {
        let unsigned = unsigned_mut(py, &serialized)?;
        for (key, value) in adds {
            // Don't let modules clobber existing unsigned fields.
            if !unsigned.contains(&**key)? {
                unsigned.set_item(&**key, pythonize(py, value)?)?;
            }
        }
    }

    // Only include fields that the client has requested.
    if let Some(fields) = &config.event_field_allowlist {
        if !fields.is_empty() {
            serialized = only_fields(py, &serialized, fields)?;
        }
    }

    // Inject any bundled aggregations. Note this happens after field filtering;
    // aggregations are always returned.
    if let Some(bundles) = bundle_aggregations {
        if let Some(aggregation) = bundles.get(event.event_id()) {
            inject_bundled_aggregations(
                py,
                time_now_ms,
                config,
                aggregation.get(),
                &serialized,
                bundle_aggregations,
                redaction_map,
                unsigned_additions,
            )?;
        }
    }

    Ok(Some(serialized))
}

/// Inject an event's bundled aggregations (references, edit, thread summary)
/// into the `m.relations` section of its serialized `unsigned`.
#[allow(clippy::too_many_arguments)]
fn inject_bundled_aggregations<'py>(
    py: Python<'py>,
    time_now_ms: i64,
    config: &SerializeEventConfig,
    aggregation: &BundledAggregations,
    serialized_event: &Bound<'py, PyDict>,
    bundle_aggregations: Option<&HashMap<String, Bound<'_, BundledAggregations>>>,
    redaction_map: &HashMap<String, Bound<'_, Event>>,
    unsigned_additions: &HashMap<String, JsonObject>,
) -> PyResult<()> {
    let serialized_aggregations = PyDict::new(py);

    if let Some(references) = &aggregation.references {
        if !references.is_empty() {
            serialized_aggregations
                .set_item(relation_type::REFERENCE, pythonize(py, references)?)?;
        }
    }

    if let Some(replace) = &aggregation.replace {
        // Bundle the *whole* edit event (serialized without its own bundled
        // aggregations). The spec (v1.5) only requires event_id/origin_server_ts/
        // sender, but per MSC3925 we include the full edit.
        // https://spec.matrix.org/v1.5/client-server-api/#server-side-aggregation-of-mreplace-relationships
        let serialized = serialize_event(
            py,
            replace.get(),
            time_now_ms,
            config,
            None,
            None,
            redaction_map,
            unsigned_additions,
            None,
        )?
        .expect("no filter supplied, so the event is never filtered out");
        serialized_aggregations.set_item(relation_type::REPLACE, serialized)?;
    }

    if let Some(thread) = &aggregation.thread {
        let thread = thread.get();
        // The thread's latest event is serialized with the same bundle map, so
        // it may recurse further.
        let serialized_latest = serialize_event(
            py,
            thread.latest_event.get(),
            time_now_ms,
            config,
            None,
            bundle_aggregations,
            redaction_map,
            unsigned_additions,
            None,
        )?
        .expect("no filter supplied, so the event is never filtered out");

        let thread_summary = PyDict::new(py);
        thread_summary.set_item("latest_event", serialized_latest)?;
        thread_summary.set_item("count", thread.count)?;
        thread_summary.set_item(
            "current_user_participated",
            thread.current_user_participated,
        )?;
        serialized_aggregations.set_item(relation_type::THREAD, thread_summary)?;
    }

    if !serialized_aggregations.is_empty() {
        let unsigned = unsigned_mut(py, serialized_event)?;
        let relations = object_entry_mut(py, &unsigned, unsigned_field::M_RELATIONS)?;
        for (key, value) in serialized_aggregations.iter() {
            relations.set_item(key, value)?;
        }
    }

    Ok(())
}

/// Serialize a single event to its client JSON shape, without recursing into
/// redactions or bundled aggregations (those are handled by the caller).
///
/// # Filtering
///
/// If a filter is supplied, this function can return `None` if the event is to be filtered out.
/// Otherwise, this function never returns `None`.
fn serialize_event_value<'py>(
    py: Python<'py>,
    event: &Event,
    time_now_ms: i64,
    config: &SerializeEventConfig,
    membership: Option<&str>,
    filter: Option<&SerializeEventFilter>,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    let d = pythonize(py, &event.parsed_event)
        .map_err(|err| PyValueError::new_err(format!("Failed to serialize event: {err}")))?
        .cast_into::<PyDict>()
        .map_err(|_| PyValueError::new_err("event did not serialize to a JSON object"))?;

    // Always include the `event_id` field in a client event. For room version
    // v3+, these aren't in the PDU event JSON.
    d.set_item(EVENT_ID, event.event_id())?;

    // Replace `age_ts` with `age`, with `age` calculated as the difference
    // between the current time and `age_ts`. This is an optional field in the
    // spec.
    //
    // We might not have an `age_ts`, e.g. if a remote server did not include
    // the `age` field in the event it sent us. Since `age_ts` is generated by
    // us, it *should* be an integer, but it is possible for it to be out of i64
    // range (e.g. if the original `age` was close to the maximum i64 value). In
    // that case, just omit `age` rather than erroring (otherwise a once valid
    // event could start failing).
    let unsigned = unsigned_mut(py, &d)?;
    if let Some(age_ts) = event.unsigned().age_ts()?.and_then(|n| n.as_i64()) {
        unsigned.set_item(unsigned_field::AGE, time_now_ms - age_ts)?;
        let _ = unsigned.del_item(unsigned_field::AGE_TS);
    }

    // Include the transaction_id / delay_id in the unsigned section if the event
    // was sent by the same session (or, where appropriate, the same sender) as
    // the one requesting the event.
    if let Some(requester) = &config.requester {
        if requester.user_id == event.sender() {
            if let Some(txn_id) = event.internal_metadata.txn_id()? {
                if let Some(event_device_id) = event.internal_metadata.device_id()? {
                    if Some(event_device_id.as_str()) == requester.device_id.as_deref() {
                        unsigned.set_item(unsigned_field::TRANSACTION_ID, txn_id)?;
                    }
                } else {
                    // No device ID is stored for some events: old events, and
                    // those created by appservices, guests, or with admin-API
                    // tokens. For those, fall back to the access token: only
                    // include the transaction ID if the event was sent from the
                    // same token (or for guests/appservices, which we can't
                    // check, so assume the same session).
                    let event_token_id = event.internal_metadata.token_id()?;
                    let token_matches = event_token_id.is_some()
                        && requester.access_token_id.is_some()
                        && event_token_id == requester.access_token_id;
                    if token_matches || requester.is_guest || requester.app_service_id.is_some() {
                        unsigned.set_item(unsigned_field::TRANSACTION_ID, txn_id)?;
                    }
                }
            }

            if let Some(delay_id) = event.internal_metadata.delay_id()? {
                unsigned.set_item(unsigned_field::DELAY_ID, delay_id)?;
            }
        }
    }

    // Strip invite/knock room state unless requested.
    if !config.include_stripped_room_state {
        let _ = unsigned.del_item(unsigned_field::INVITE_ROOM_STATE);
        let _ = unsigned.del_item(unsigned_field::KNOCK_ROOM_STATE);
    }

    if config.as_client_event {
        apply_event_format(config.event_format, &d)?;
    }

    // Ensure the room_id field is set for create events in MSC4291 rooms.
    if event.r#type() == M_ROOM_CREATE && event.room_version.msc4291_room_ids_as_hashes {
        d.set_item(ROOM_ID, event.room_id())?;
    }

    // A redaction stores the redacted event ID in different places depending
    // on the room version (top-level `redacts` vs `content.redacts`). It's
    // already in the version-correct place; copy it to the *other* one too,
    // for forwards/backwards-compatibility with clients.
    if event.r#type() == M_ROOM_REDACTION {
        let redacts = event.redacts();
        // Skip a present-but-null value: the Python `e.redacts` property
        // surfaced JSON null as `None`, and the old code guarded with
        // `e.redacts is not None`.
        if let Some(redacts) = redacts.filter(|v| !v.is_null()) {
            let redacts = pythonize(py, redacts)?;
            if event.room_version.updated_redaction_rules {
                d.set_item(REDACTS, redacts)?;
            } else {
                object_entry_mut(py, &d, CONTENT)?.set_item(REDACTS, redacts)?;
            }
        }
    }

    if config.include_admin_metadata {
        if event.internal_metadata.soft_failed()? {
            unsigned.set_item(unsigned_field::SOFT_FAILED, true)?;
        }
        if event.internal_metadata.policy_server_spammy()? {
            unsigned.set_item(unsigned_field::POLICY_SERVER_SPAMMY, true)?;
        }
    }

    if config.msc4354_enabled {
        // The remaining stickiness of the event, or `None` if the event is not
        // sticky or its stickiness has expired.
        let sticky_remaining_ms = event
            .locally_sticky_until_ts()?
            .map(|sticky_expiry_until| sticky_expiry_until - time_now_ms)
            .filter(|sticky_remaining_ms| *sticky_remaining_ms > 0);
        if let Some(sticky_remaining_ms) = sticky_remaining_ms {
            unsigned.set_item(unsigned_field::STICKY_TTL, sticky_remaining_ms)?;
        } else if filter.is_some_and(|filter| filter.sticky_only) {
            // Not sticky, or its stickiness has expired: filter it out.
            return Ok(None);
        }
    }

    if let Some(membership) = membership {
        unsigned.set_item(unsigned_field::MEMBERSHIP, membership)?;
    }

    Ok(Some(d))
}

/// Apply the client event format transform in place.
fn apply_event_format(format: EventFormat, d: &Bound<'_, PyDict>) -> PyResult<()> {
    match format {
        EventFormat::Raw => {}
        EventFormat::ClientV2 => format_for_client_v2(d)?,
        EventFormat::ClientV2WithoutRoomId => {
            format_for_client_v2(d)?;
            let _ = d.del_item(ROOM_ID);
        }
        EventFormat::ClientV1 => {
            format_for_client_v2(d)?;

            if let Some(sender) = d.get_item(SENDER)? {
                if !sender.is_none() {
                    d.set_item(USER_ID, sender)?;
                }
            }

            if let Some(unsigned) = d.get_item(UNSIGNED)? {
                if let Ok(unsigned) = unsigned.cast::<PyDict>() {
                    for key in V1_COPY_KEYS {
                        if let Some(value) = unsigned.get_item(key)? {
                            d.set_item(key, value)?;
                        }
                    }
                }
            }
        }
    }
    Ok(())
}

fn format_for_client_v2(d: &Bound<'_, PyDict>) -> PyResult<()> {
    for key in V2_DROP_KEYS {
        if d.contains(key)? {
            d.del_item(key)?;
        }
    }
    Ok(())
}

/// Serialize an event that only exists as JSON, such as a synthetic event that
/// is never persisted.
///
/// Only the event format and the field allowlist from `config` apply: there is
/// no stored event to take the age, transaction ID, redaction or bundled
/// aggregations from.
#[pyfunction]
pub fn serialize_synthetic_event<'py>(
    py: Python<'py>,
    event: Bound<'py, PyAny>,
    config: &SerializeEventConfig,
) -> PyResult<Bound<'py, PyAny>> {
    let d: Map<String, Value> = depythonize(&event)?;
    let d = pythonize(py, &Value::Object(d))?
        .cast_into::<PyDict>()
        .map_err(|_| PyValueError::new_err("event did not serialize to a JSON object"))?;

    if config.as_client_event {
        apply_event_format(config.event_format, &d)?;
    }

    if let Some(fields) = &config.event_field_allowlist {
        if !fields.is_empty() {
            return Ok(only_fields(py, &d, fields)?.into_any());
        }
    }

    Ok(d.into_any())
}

// Standalone versions of the client format transforms, re-exported from
// `synapse.events.utils` purely as a backwards compatibility hack: they have
// never been part of the module API and modules shouldn't be pulling them in,
// but some in the wild import them from there anyway. They may be removed in
// the future; nothing in Synapse itself should use them.
//
// Unlike [`apply_event_format`], these mutate a Python dict in place and
// return it, matching the original Python implementations that used to live
// in `synapse/events/utils.py`.

/// Return the event dict unchanged (federation format).
#[pyfunction]
pub fn format_event_raw(d: Bound<'_, PyDict>) -> Bound<'_, PyDict> {
    d
}

/// Apply the legacy `/events`-style v1 client format to `d` in place.
#[pyfunction]
pub fn format_event_for_client_v1(d: Bound<'_, PyDict>) -> PyResult<Bound<'_, PyDict>> {
    let d = format_event_for_client_v2(d)?;

    if let Some(sender) = d.get_item(SENDER)? {
        if !sender.is_none() {
            d.set_item(USER_ID, sender)?;
        }
    }

    // As in the original Python (`d["unsigned"]`), a missing `unsigned` key
    // raises `KeyError`.
    let unsigned = d.as_any().get_item(UNSIGNED)?;
    for key in V1_COPY_KEYS {
        if unsigned.contains(key)? {
            d.set_item(key, unsigned.get_item(key)?)?;
        }
    }

    Ok(d)
}

/// Apply the `/sync`-style v2 client format to `d` in place.
#[pyfunction]
pub fn format_event_for_client_v2(d: Bound<'_, PyDict>) -> PyResult<Bound<'_, PyDict>> {
    for key in V2_DROP_KEYS {
        // Equivalent to `d.pop(key, None)`.
        if d.contains(key)? {
            d.del_item(key)?;
        }
    }
    Ok(d)
}

/// Apply the v2 client format to `d` in place, additionally stripping `room_id`.
#[pyfunction]
pub fn format_event_for_client_v2_without_room_id(
    d: Bound<'_, PyDict>,
) -> PyResult<Bound<'_, PyDict>> {
    let d = format_event_for_client_v2(d)?;
    if d.contains(ROOM_ID)? {
        d.del_item(ROOM_ID)?;
    }
    Ok(d)
}

/// Return a reference to `map["unsigned"]`, creating it as an empty dict if it
/// is missing.
fn unsigned_mut<'py>(
    py: Python<'py>,
    map: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyDict>> {
    object_entry_mut(py, map, UNSIGNED)
}

/// Return a reference to `map[key]`, creating it as an empty dict if missing,
/// and raising `TypeError` if it exists but is not a dict.
fn object_entry_mut<'py>(
    py: Python<'py>,
    map: &Bound<'py, PyDict>,
    key: &str,
) -> PyResult<Bound<'py, PyDict>> {
    if let Some(value) = map.get_item(key)? {
        return value.cast_into::<PyDict>().map_err(|_| {
            PyTypeError::new_err(format!("Expected an object for key '{key}'"))
        });
    }

    let obj = PyDict::new(py);
    map.set_item(key, &obj)?;
    Ok(obj)
}

/// Return a new dict containing only the given (possibly dotted) field paths,
/// implementing the `event_field_allowlist` client filter.
fn only_fields<'py>(
    py: Python<'py>,
    dictionary: &Bound<'py, PyDict>,
    fields: &[String],
) -> PyResult<Bound<'py, PyDict>> {
    let output = PyDict::new(py);
    for field in fields {
        copy_field(py, dictionary, &output, &split_field(field))?;
    }
    Ok(output)
}

/// Copy a single (possibly nested) field path from `src` into `dst`, creating
/// intermediate dicts in `dst` as needed. A missing path is a no-op.
fn copy_field<'py>(
    py: Python<'py>,
    src: &Bound<'py, PyDict>,
    dst: &Bound<'py, PyDict>,
    field: &[String],
) -> PyResult<()> {
    if field.is_empty() {
        return Ok(());
    }
    if field.len() == 1 {
        if let Some(value) = src.get_item(field[0].as_str())? {
            dst.set_item(field[0].as_str(), value)?;
        }
        return Ok(());
    }

    let (key_to_move, parents) = field.split_last().expect("field is non-empty");

    // Drill down into `src`.
    let mut sub = src.clone();
    for parent in parents {
        let Some(value) = sub.get_item(parent.as_str())? else {
            return Ok(());
        };
        match value.cast_into::<PyDict>() {
            Ok(obj) => sub = obj,
            Err(_) => return Ok(()),
        }
    }

    let Some(value) = sub.get_item(key_to_move.as_str())? else {
        return Ok(());
    };

    // Build the nested dicts in `dst` as required.
    let mut out = dst.clone();
    for parent in parents {
        let next = object_entry_mut(py, &out, parent.as_str())?;
        out = next;
    }
    out.set_item(key_to_move.as_str(), value)?;

    Ok(())
}

/// Split a dotted field path into its components, splitting on unescaped dots
/// and removing the escaping. A literal `.` or `\` in a key is escaped with `\`.
fn split_field(field: &str) -> Vec<String> {
    let bytes = field.as_bytes();
    let mut result = Vec::new();
    let mut prev_start = 0;

    for (i, &b) in bytes.iter().enumerate() {
        if b != b'.' {
            continue;
        }
        // Count the run of backslashes immediately preceding the dot. The dot is
        // escaped iff that count is odd.
        let mut backslashes = 0;
        let mut j = i;
        while j > 0 && bytes[j - 1] == b'\\' {
            backslashes += 1;
            j -= 1;
        }
        if backslashes % 2 == 0 {
            result.push(unescape(&field[prev_start..i]));
            prev_start = i + 1;
        }
    }

    result.push(unescape(&field[prev_start..]));
    result
}

/// Remove field-path escaping: `\\` and `\.` collapse to the second character;
/// any other `\x` is left as-is.
fn unescape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut chars = s.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\\' {
            match chars.peek() {
                Some(&c @ ('\\' | '.')) => {
                    out.push(c);
                    chars.next();
                }
                _ => out.push('\\'),
            }
        } else {
            out.push(c);
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use pyo3::IntoPyObject;

    use super::*;

    #[test]
    fn test_split_field() {
        // Ported from the Python `SplitFieldTestCase` that previously lived in
        // tests/events/test_utils.py (removed alongside `_split_field`).
        let cases: &[(&str, &[&str])] = &[
            // A field with no dots.
            ("m", &["m"]),
            // Simple dotted fields.
            ("m.foo", &["m", "foo"]),
            ("m.foo.bar", &["m", "foo", "bar"]),
            // Backslash is used as an escape character.
            (r"m\.foo", &["m.foo"]),
            (r"m\\.foo", &["m\\", "foo"]),
            (r"m\\\.foo", &[r"m\.foo"]),
            (r"m\\\\.foo", &["m\\\\", "foo"]),
            (r"m\foo", &[r"m\foo"]),
            (r"m\\foo", &[r"m\foo"]),
            (r"m\\\foo", &[r"m\\foo"]),
            (r"m\\\\foo", &[r"m\\foo"]),
            // Ensure that escapes at the end don't cause issues.
            ("m.foo\\", &["m", "foo\\"]),
            (r"m.foo\.", &["m", "foo."]),
            (r"m.foo\\.", &["m", "foo\\", ""]),
            (r"m.foo\\\.", &["m", r"foo\."]),
            // Empty parts (corresponding to empty-string properties) are allowed.
            (".m", &["", "m"]),
            ("..m", &["", "", "m"]),
            ("m.", &["m", ""]),
            ("m..", &["m", "", ""]),
            ("m..foo", &["m", "", "foo"]),
            // Invalid escape sequences are left alone.
            (r"\m", &[r"\m"]),
        ];

        for (input, expected) in cases {
            let expected: Vec<String> = expected.iter().map(|s| s.to_string()).collect();
            assert_eq!(split_field(input), expected, "split_field({input:?})");
        }
    }

    #[test]
    fn test_only_fields_with_py_dict() {
        Python::initialize();
        Python::attach(|py| {
            let src = PyDict::new(py);
            let content = PyDict::new(py);
            content.set_item("body", "hello").unwrap();
            content.set_item("other", "ignored").unwrap();
            src.set_item("content", content).unwrap();
            src.set_item("type", "m.room.message").unwrap();

            let fields = vec!["content.body".to_owned(), "type".to_owned()];
            let output = only_fields(py, &src, &fields).unwrap();

            assert_eq!(output.len(), 2);
            assert_eq!(
                output
                    .get_item("type")
                    .unwrap()
                    .unwrap()
                    .extract::<&str>()
                    .unwrap(),
                "m.room.message"
            );
            let out_content = output
                .get_item("content")
                .unwrap()
                .unwrap()
                .cast_into::<PyDict>()
                .unwrap();
            assert_eq!(out_content.len(), 1);
            assert_eq!(
                out_content
                    .get_item("body")
                    .unwrap()
                    .unwrap()
                    .extract::<&str>()
                    .unwrap(),
                "hello"
            );
        });
    }

    #[test]
    fn test_serialize_event_value_python_dict() {
        Python::initialize();
        Python::attach(|py| {
            let json = r#"{"auth_events":[],"prev_events":[],"type":"m.room.message","sender":"@user:id","content":{"body":"hi"},"depth":0,"room_id":"!room:id","event_id":"$event:id","origin_server_ts":0,"hashes":{},"signatures":{},"unsigned":{"age_ts":1000}}"#;
            let room_version = (&crate::room_versions::RoomVersion::V1)
                .into_pyobject(py)
                .unwrap();
            let event = Event::new_from_py(py, json, room_version.as_any(), &PyDict::new(py), None)
                .unwrap();
            let config = SerializeEventConfig {
                as_client_event: true,
                event_format: EventFormat::ClientV2,
                requester: None,
                event_field_allowlist: None,
                include_stripped_room_state: false,
                include_admin_metadata: false,
                msc4354_enabled: false,
            };

            let output = serialize_event_value(py, &event, 1500, &config, None, None)
                .unwrap()
                .unwrap();

            assert_eq!(
                output
                    .get_item("event_id")
                    .unwrap()
                    .unwrap()
                    .extract::<&str>()
                    .unwrap(),
                "$event:id"
            );
            let unsigned = output
                .get_item("unsigned")
                .unwrap()
                .unwrap()
                .cast_into::<PyDict>()
                .unwrap();
            assert_eq!(
                unsigned
                    .get_item("age")
                    .unwrap()
                    .unwrap()
                    .extract::<i64>()
                    .unwrap(),
                500
            );
            assert!(unsigned.get_item("age_ts").unwrap().is_none());
            assert!(output.get_item("hashes").unwrap().is_none());
        });
    }
}
