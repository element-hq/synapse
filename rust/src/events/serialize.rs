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

use std::{collections::HashMap, sync::RwLockReadGuard};

use pyo3::{
    exceptions::{PyTypeError, PyValueError},
    pyclass, pyfunction, pymethods,
    types::{PyAnyMethods, PyBytes, PyDict, PyDictMethods},
    Bound, PyAny, PyResult, Python,
};
use pythonize::{depythonize, pythonize};
use serde::{ser::SerializeMap, Serialize, Serializer};
use serde_json::{Map, Number, Value};

use crate::{
    events::{
        formats::EventFormatEnum,
        unsigned::UnsignedInner,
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

    if use_wrapper(config) {
        let lookups = Lookups {
            time_now_ms,
            config,
            redaction_map: &redaction_map,
            unsigned_additions: &unsigned_additions,
        };
        return events
            .iter()
            .map(|(event, membership)| {
                let prepared = prepare_client_event(
                    event.get(),
                    &lookups,
                    membership.as_deref(),
                    bundle_aggregations.as_ref(),
                    filter,
                )?;
                Ok(prepared.map(|p| pythonize(py, &p)).transpose()?)
            })
            .collect();
    }

    events
        .iter()
        .map(|(event, membership)| {
            let serialized = serialize_event(
                event.get(),
                time_now_ms,
                config,
                membership.as_deref(),
                bundle_aggregations.as_ref(),
                &redaction_map,
                &unsigned_additions,
                filter,
            )?;
            Ok(serialized
                .map(|serialized| pythonize(py, &Value::Object(serialized)))
                .transpose()?)
        })
        .collect()
}

/// Benchmark only: serialize a batch straight to a JSON array, without
/// building Python objects.
#[pyfunction]
#[pyo3(signature = (
    events,
    time_now_ms,
    config,
    *,
    bundle_aggregations = None,
    redaction_map = None,
    unsigned_additions = None,
))]
pub fn serialize_events_json<'py>(
    py: Python<'py>,
    events: Vec<(Bound<'py, Event>, Option<String>)>,
    time_now_ms: i64,
    config: &SerializeEventConfig,
    bundle_aggregations: Option<HashMap<String, Bound<'py, BundledAggregations>>>,
    redaction_map: Option<HashMap<String, Bound<'py, Event>>>,
    unsigned_additions: Option<HashMap<String, JsonObject>>,
) -> PyResult<Bound<'py, PyBytes>> {
    let redaction_map = redaction_map.unwrap_or_default();
    let unsigned_additions = unsigned_additions.unwrap_or_default();

    let mut out = Vec::with_capacity(events.len() * 512);
    out.push(b'[');
    if use_wrapper(config) {
        let lookups = Lookups {
            time_now_ms,
            config,
            redaction_map: &redaction_map,
            unsigned_additions: &unsigned_additions,
        };
        for (i, (event, membership)) in events.iter().enumerate() {
            let prepared = prepare_client_event(
                event.get(),
                &lookups,
                membership.as_deref(),
                bundle_aggregations.as_ref(),
                None,
            )?
            .expect("no filter supplied, so the event is never filtered out");
            if i > 0 {
                out.push(b',');
            }
            serde_json::to_writer(&mut out, &prepared)
                .map_err(|err| PyValueError::new_err(err.to_string()))?;
        }
        out.push(b']');
        return Ok(PyBytes::new(py, &out));
    }
    for (i, (event, membership)) in events.iter().enumerate() {
        let serialized = serialize_event(
            event.get(),
            time_now_ms,
            config,
            membership.as_deref(),
            bundle_aggregations.as_ref(),
            &redaction_map,
            &unsigned_additions,
            None,
        )?
        .expect("no filter supplied, so the event is never filtered out");
        if i > 0 {
            out.push(b',');
        }
        serde_json::to_writer(&mut out, &serialized)
            .map_err(|err| PyValueError::new_err(err.to_string()))?;
    }
    out.push(b']');
    Ok(PyBytes::new(py, &out))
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
fn serialize_event(
    event: &Event,
    time_now_ms: i64,
    config: &SerializeEventConfig,
    membership: Option<&str>,
    bundle_aggregations: Option<&HashMap<String, Bound<'_, BundledAggregations>>>,
    redaction_map: &HashMap<String, Bound<'_, Event>>,
    unsigned_additions: &HashMap<String, JsonObject>,
    filter: Option<&SerializeEventFilter>,
) -> PyResult<Option<Map<String, Value>>> {
    let Some(mut serialized) =
        serialize_event_value(event, time_now_ms, config, membership, filter)?
    else {
        // Event was filtered out
        return Ok(None);
    };

    // If the event was redacted, include the (pre-fetched) redaction event in
    // the serialized event's unsigned section.
    if let Some(redacted_by) = event.internal_metadata.redacted_by()? {
        unsigned_mut(&mut serialized)?.insert(
            unsigned_field::REDACTED_BY.to_owned(),
            Value::String(redacted_by.clone()),
        );

        if let Some(redaction_event) = redaction_map.get(&redacted_by) {
            let serialized_redaction = Value::Object(
                serialize_event_value(redaction_event.get(), time_now_ms, config, None, None)?
                    .expect("no filter supplied, so the event is never filtered out"),
            );
            unsigned_mut(&mut serialized)?.insert(
                unsigned_field::REDACTED_BECAUSE.to_owned(),
                serialized_redaction.clone(),
            );
            // The v1 client format (apply_event_format) copies redacted_because
            // up to the top level, but since we add it after that runs, do it
            // here too.
            if config.as_client_event && config.event_format == EventFormat::ClientV1 {
                serialized.insert(
                    unsigned_field::REDACTED_BECAUSE.to_owned(),
                    serialized_redaction,
                );
            }
        }
    }

    // Merge in the module-callback additions. Start from a copy of the additions
    // and overlay the event's own unsigned on top, so modules can't clobber
    // existing fields.
    if let Some(adds) = unsigned_additions.get(event.event_id()) {
        let unsigned = unsigned_mut(&mut serialized)?;
        for (key, value) in adds {
            // Don't let modules clobber existing unsigned fields.
            if let serde_json::map::Entry::Vacant(entry) = unsigned.entry(&**key) {
                entry.insert(value.clone());
            }
        }
    }

    // Only include fields that the client has requested.
    if let Some(fields) = &config.event_field_allowlist {
        if !fields.is_empty() {
            serialized = only_fields(&serialized, fields)?;
        }
    }

    // Inject any bundled aggregations. Note this happens after field filtering;
    // aggregations are always returned.
    if let Some(bundles) = bundle_aggregations {
        if let Some(aggregation) = bundles.get(event.event_id()) {
            inject_bundled_aggregations(
                time_now_ms,
                config,
                aggregation.get(),
                &mut serialized,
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
fn inject_bundled_aggregations(
    time_now_ms: i64,
    config: &SerializeEventConfig,
    aggregation: &BundledAggregations,
    serialized_event: &mut Map<String, Value>,
    bundle_aggregations: Option<&HashMap<String, Bound<'_, BundledAggregations>>>,
    redaction_map: &HashMap<String, Bound<'_, Event>>,
    unsigned_additions: &HashMap<String, JsonObject>,
) -> PyResult<()> {
    let mut serialized_aggregations = Map::new();

    if let Some(references) = &aggregation.references {
        if !references.is_empty() {
            serialized_aggregations.insert(
                relation_type::REFERENCE.to_owned(),
                Value::Object(
                    references
                        .iter()
                        .map(|(k, v)| (k.clone().into_string(), v.clone()))
                        .collect(),
                ),
            );
        }
    }

    if let Some(replace) = &aggregation.replace {
        // Bundle the *whole* edit event (serialized without its own bundled
        // aggregations). The spec (v1.5) only requires event_id/origin_server_ts/
        // sender, but per MSC3925 we include the full edit.
        // https://spec.matrix.org/v1.5/client-server-api/#server-side-aggregation-of-mreplace-relationships
        let serialized = serialize_event(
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
        serialized_aggregations
            .insert(relation_type::REPLACE.to_owned(), Value::Object(serialized));
    }

    if let Some(thread) = &aggregation.thread {
        let thread = thread.get();
        // The thread's latest event is serialized with the same bundle map, so
        // it may recurse further.
        let serialized_latest = serialize_event(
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

        let mut thread_summary = Map::new();
        thread_summary.insert("latest_event".to_owned(), Value::Object(serialized_latest));
        thread_summary.insert(
            "count".to_owned(),
            Value::Number(Number::from(thread.count)),
        );
        thread_summary.insert(
            "current_user_participated".to_owned(),
            Value::Bool(thread.current_user_participated),
        );
        serialized_aggregations.insert(
            relation_type::THREAD.to_owned(),
            Value::Object(thread_summary),
        );
    }

    if !serialized_aggregations.is_empty() {
        let unsigned = unsigned_mut(serialized_event)?;
        let relations = object_entry_mut(unsigned, unsigned_field::M_RELATIONS)?;
        for (key, value) in serialized_aggregations {
            relations.insert(key, value);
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
fn serialize_event_value(
    event: &Event,
    time_now_ms: i64,
    config: &SerializeEventConfig,
    membership: Option<&str>,
    filter: Option<&SerializeEventFilter>,
) -> PyResult<Option<Map<String, Value>>> {
    let mut d: Map<String, Value> = match serde_json::to_value(&event.parsed_event) {
        Ok(Value::Object(map)) => map,
        Ok(_) => {
            return Err(PyValueError::new_err(
                "event did not serialize to a JSON object",
            ))
        }
        Err(err) => {
            return Err(PyValueError::new_err(format!(
                "Failed to serialize event: {err}"
            )))
        }
    };

    // Always include the `event_id` field in a client event. For room version
    // v3+, these aren't in the PDU event JSON.
    d.insert(
        EVENT_ID.to_owned(),
        Value::String(event.event_id().to_owned()),
    );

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
    let unsigned = unsigned_mut(&mut d)?;
    if let Some(age_ts) = event.unsigned().age_ts()?.and_then(|n| n.as_i64()) {
        unsigned.insert(
            unsigned_field::AGE.to_owned(),
            Value::Number(Number::from(time_now_ms - age_ts)),
        );
        unsigned.remove(unsigned_field::AGE_TS);
    }

    // Include the transaction_id / delay_id in the unsigned section if the event
    // was sent by the same session (or, where appropriate, the same sender) as
    // the one requesting the event.
    if let Some(requester) = &config.requester {
        if requester.user_id == event.sender() {
            if let Some(txn_id) = event.internal_metadata.txn_id()? {
                if let Some(event_device_id) = event.internal_metadata.device_id()? {
                    if Some(event_device_id.as_str()) == requester.device_id.as_deref() {
                        unsigned_mut(&mut d)?.insert(
                            unsigned_field::TRANSACTION_ID.to_owned(),
                            Value::String(txn_id),
                        );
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
                        unsigned_mut(&mut d)?.insert(
                            unsigned_field::TRANSACTION_ID.to_owned(),
                            Value::String(txn_id),
                        );
                    }
                }
            }

            if let Some(delay_id) = event.internal_metadata.delay_id()? {
                unsigned_mut(&mut d)?
                    .insert(unsigned_field::DELAY_ID.to_owned(), Value::String(delay_id));
            }
        }
    }

    // Strip invite/knock room state unless requested.
    if !config.include_stripped_room_state {
        let unsigned = unsigned_mut(&mut d)?;
        unsigned.remove(unsigned_field::INVITE_ROOM_STATE);
        unsigned.remove(unsigned_field::KNOCK_ROOM_STATE);
    }

    if config.as_client_event {
        apply_event_format(config.event_format, &mut d);
    }

    // Ensure the room_id field is set for create events in MSC4291 rooms.
    if event.r#type() == M_ROOM_CREATE && event.room_version.msc4291_room_ids_as_hashes {
        d.insert(
            ROOM_ID.to_owned(),
            Value::String(event.room_id().to_owned()),
        );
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
            let redacts = redacts.clone();
            if event.room_version.updated_redaction_rules {
                d.insert(REDACTS.to_owned(), redacts);
            } else {
                object_entry_mut(&mut d, CONTENT)?.insert(REDACTS.to_owned(), redacts);
            }
        }
    }

    let unsigned = unsigned_mut(&mut d)?;
    if config.include_admin_metadata {
        if event.internal_metadata.soft_failed()? {
            unsigned.insert(unsigned_field::SOFT_FAILED.to_owned(), Value::Bool(true));
        }
        if event.internal_metadata.policy_server_spammy()? {
            unsigned.insert(
                unsigned_field::POLICY_SERVER_SPAMMY.to_owned(),
                Value::Bool(true),
            );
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
            unsigned.insert(
                unsigned_field::STICKY_TTL.to_owned(),
                Value::Number(Number::from(sticky_remaining_ms)),
            );
        } else if filter.is_some_and(|filter| filter.sticky_only) {
            // Not sticky, or its stickiness has expired: filter it out.
            return Ok(None);
        }
    }

    if let Some(membership) = membership {
        unsigned.insert(
            unsigned_field::MEMBERSHIP.to_owned(),
            Value::String(membership.to_owned()),
        );
    }

    Ok(Some(d))
}

/// Apply the client event format transform in place.
fn apply_event_format(format: EventFormat, d: &mut Map<String, Value>) {
    match format {
        EventFormat::Raw => {}
        EventFormat::ClientV2 => format_for_client_v2(d),
        EventFormat::ClientV2WithoutRoomId => {
            format_for_client_v2(d);
            d.remove(ROOM_ID);
        }
        EventFormat::ClientV1 => {
            format_for_client_v2(d);

            let sender = d.get(SENDER).filter(|v| !v.is_null()).cloned();
            if let Some(sender) = sender {
                d.insert(USER_ID.to_owned(), sender);
            }

            let mut to_copy = Vec::new();
            if let Some(Value::Object(unsigned)) = d.get(UNSIGNED) {
                for key in V1_COPY_KEYS {
                    if let Some(value) = unsigned.get(key) {
                        to_copy.push((key.to_owned(), value.clone()));
                    }
                }
            }
            for (key, value) in to_copy {
                d.insert(key, value);
            }
        }
    }
}

fn format_for_client_v2(d: &mut Map<String, Value>) {
    for key in V2_DROP_KEYS {
        d.remove(key);
    }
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
    let mut d: Map<String, Value> = depythonize(&event)?;

    if config.as_client_event {
        apply_event_format(config.event_format, &mut d);
    }

    if let Some(fields) = &config.event_field_allowlist {
        if !fields.is_empty() {
            d = only_fields(&d, fields)?;
        }
    }

    Ok(pythonize(py, &Value::Object(d))?)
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

/// Return a mutable reference to `map["unsigned"]`, creating it as an empty
/// object if it is missing or not an object.
fn unsigned_mut(map: &mut Map<String, Value>) -> PyResult<&mut Map<String, Value>> {
    object_entry_mut(map, UNSIGNED)
}

/// Return a mutable reference to `map[key]`, creating it as an empty object if
/// missing or not an object.
fn object_entry_mut<'a>(
    map: &'a mut Map<String, Value>,
    key: &str,
) -> PyResult<&'a mut Map<String, Value>> {
    let entry = map
        .entry(key.to_owned())
        .or_insert_with(|| Value::Object(Map::new()));

    let Some(obj) = entry.as_object_mut() else {
        return Err(PyTypeError::new_err(format!(
            "Expected an object for key '{key}'"
        )));
    };

    Ok(obj)
}

/// Return a new map containing only the given (possibly dotted) field paths,
/// implementing the `event_field_allowlist` client filter.
fn only_fields(dictionary: &Map<String, Value>, fields: &[String]) -> PyResult<Map<String, Value>> {
    let mut output = Map::new();
    for field in fields {
        copy_field(dictionary, &mut output, &split_field(field))?;
    }
    Ok(output)
}

/// Copy a single (possibly nested) field path from `src` into `dst`, creating
/// intermediate objects in `dst` as needed. A missing path is a no-op.
fn copy_field(
    src: &Map<String, Value>,
    dst: &mut Map<String, Value>,
    field: &[String],
) -> PyResult<()> {
    if field.is_empty() {
        return Ok(());
    }
    if field.len() == 1 {
        if let Some(value) = src.get(&field[0]) {
            dst.insert(field[0].clone(), value.clone());
        }
        return Ok(());
    }

    let (key_to_move, parents) = field.split_last().expect("field is non-empty");

    // Drill down into `src`.
    let mut sub = src;
    for parent in parents {
        match sub.get(parent) {
            Some(Value::Object(obj)) => sub = obj,
            _ => return Ok(()),
        }
    }

    let Some(value) = sub.get(key_to_move) else {
        return Ok(());
    };
    let value = value.clone();

    // Build the nested objects in `dst` as required.
    let mut out = dst;
    for parent in parents {
        out = object_entry_mut(out, parent)?;
    }
    out.insert(key_to_move.clone(), value);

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

// ---------------------------------------------------------------------------
// Serialize wrapper prototype.
//
// `prepare_*` does everything that can fail (metadata reads, lookups, the
// sticky filter) and builds a tree of borrowed structs. The `Serialize` impls
// then write the client v2 shape straight to any serde serializer:
// `pythonize` for Python, `serde_json::to_writer` for bytes. No `Value` tree.
// ---------------------------------------------------------------------------

/// Whether the wrapper handles this config. Other formats and field
/// allowlists go through the `Map` based code above.
fn use_wrapper(config: &SerializeEventConfig) -> bool {
    config.as_client_event
        && matches!(
            config.event_format,
            EventFormat::ClientV2 | EventFormat::ClientV2WithoutRoomId
        )
        && config
            .event_field_allowlist
            .as_ref()
            .map_or(true, |fields| fields.is_empty())
}

/// The batch-wide inputs shared by every event.
struct Lookups<'a, 'py> {
    time_now_ms: i64,
    config: &'a SerializeEventConfig,
    redaction_map: &'a HashMap<String, Bound<'py, Event>>,
    unsigned_additions: &'a HashMap<String, JsonObject>,
}

/// Where the extra copy of a redaction's `redacts` goes.
enum RedactsCopy<'a> {
    TopLevel(&'a Value),
    InContent(&'a Value),
}

/// A client v2 event, ready to serialize.
pub struct ClientEvent<'a> {
    event: &'a Event,
    include_room_id: bool,
    redacts: Option<RedactsCopy<'a>>,
    unsigned: ClientUnsigned<'a>,
}

struct ClientUnsigned<'a> {
    stored: RwLockReadGuard<'a, UnsignedInner>,
    /// `age`, or `None` to keep `age_ts` as stored.
    age: Option<i64>,
    include_stripped_state: bool,
    transaction_id: Option<String>,
    delay_id: Option<String>,
    soft_failed: bool,
    policy_server_spammy: bool,
    sticky_ttl: Option<i64>,
    membership: Option<&'a str>,
    redacted_by: Option<String>,
    redacted_because: Option<Box<ClientEvent<'a>>>,
    module_additions: Option<&'a JsonObject>,
    relations: Option<ClientRelations<'a>>,
}

struct ClientRelations<'a> {
    references: Option<&'a JsonObject>,
    replace: Option<Box<ClientEvent<'a>>>,
    thread: Option<ClientThread<'a>>,
    /// A module's own `m.relations` object. Our keys win.
    module_extra: Option<&'a serde_json::Map<String, Value>>,
}

struct ClientThread<'a> {
    latest_event: Box<ClientEvent<'a>>,
    count: i64,
    current_user_participated: bool,
}

/// The equivalent of `serialize_event`: the event plus its redaction, module
/// additions and bundled aggregations.
fn prepare_client_event<'a>(
    event: &'a Event,
    lookups: &Lookups<'a, '_>,
    membership: Option<&'a str>,
    bundle_aggregations: Option<&'a HashMap<String, Bound<'_, BundledAggregations>>>,
    filter: Option<&SerializeEventFilter>,
) -> PyResult<Option<ClientEvent<'a>>> {
    let Some(mut prepared) = prepare_client_event_value(event, lookups, membership, filter)? else {
        return Ok(None);
    };

    if let Some(redacted_by) = event.internal_metadata.redacted_by()? {
        if let Some(redaction_event) = lookups.redaction_map.get(&redacted_by) {
            let redaction = prepare_client_event_value(redaction_event.get(), lookups, None, None)?
                .expect("no filter supplied, so the event is never filtered out");
            prepared.unsigned.redacted_because = Some(Box::new(redaction));
        }
        prepared.unsigned.redacted_by = Some(redacted_by);
    }

    prepared.unsigned.module_additions = lookups.unsigned_additions.get(event.event_id());

    if let Some(bundles) = bundle_aggregations {
        if let Some(aggregation) = bundles.get(event.event_id()) {
            let aggregation: &'a BundledAggregations = aggregation.get();
            let mut relations = ClientRelations {
                references: aggregation.references.as_ref().filter(|r| !r.is_empty()),
                replace: None,
                thread: None,
                module_extra: None,
            };
            if let Some(replace) = &aggregation.replace {
                let edit = prepare_client_event(replace.get(), lookups, None, None, None)?
                    .expect("no filter supplied, so the event is never filtered out");
                relations.replace = Some(Box::new(edit));
            }
            if let Some(thread) = &aggregation.thread {
                let thread = thread.get();
                let latest = prepare_client_event(
                    thread.latest_event.get(),
                    lookups,
                    None,
                    bundle_aggregations,
                    None,
                )?
                .expect("no filter supplied, so the event is never filtered out");
                relations.thread = Some(ClientThread {
                    latest_event: Box::new(latest),
                    count: thread.count,
                    current_user_participated: thread.current_user_participated,
                });
            }
            if relations.references.is_some()
                || relations.replace.is_some()
                || relations.thread.is_some()
            {
                if let Some(adds) = prepared.unsigned.module_additions {
                    match adds.get_field(unsigned_field::M_RELATIONS) {
                        None => {}
                        Some(Value::Object(obj)) => relations.module_extra = Some(obj),
                        Some(_) => {
                            return Err(PyTypeError::new_err(format!(
                                "Expected an object for key '{}'",
                                unsigned_field::M_RELATIONS
                            )))
                        }
                    }
                }
                prepared.unsigned.relations = Some(relations);
            }
        }
    }

    Ok(Some(prepared))
}

/// The equivalent of `serialize_event_value`.
fn prepare_client_event_value<'a>(
    event: &'a Event,
    lookups: &Lookups<'a, '_>,
    membership: Option<&'a str>,
    filter: Option<&SerializeEventFilter>,
) -> PyResult<Option<ClientEvent<'a>>> {
    let config = lookups.config;
    let time_now_ms = lookups.time_now_ms;
    let stored = event.parsed_event.unsigned.read()?;

    let age = stored
        .persisted_fields
        .age_ts
        .as_ref()
        .and_then(|n| n.as_i64())
        .map(|age_ts| time_now_ms - age_ts);

    let mut transaction_id = None;
    let mut delay_id = None;
    if let Some(requester) = &config.requester {
        if requester.user_id == event.sender() {
            if let Some(txn_id) = event.internal_metadata.txn_id()? {
                if let Some(event_device_id) = event.internal_metadata.device_id()? {
                    if Some(event_device_id.as_str()) == requester.device_id.as_deref() {
                        transaction_id = Some(txn_id);
                    }
                } else {
                    let event_token_id = event.internal_metadata.token_id()?;
                    let token_matches = event_token_id.is_some()
                        && requester.access_token_id.is_some()
                        && event_token_id == requester.access_token_id;
                    if token_matches || requester.is_guest || requester.app_service_id.is_some() {
                        transaction_id = Some(txn_id);
                    }
                }
            }
            delay_id = event.internal_metadata.delay_id()?;
        }
    }

    let is_create = event.r#type() == M_ROOM_CREATE;
    let include_room_id = config.event_format == EventFormat::ClientV2
        || (is_create && event.room_version.msc4291_room_ids_as_hashes);

    let mut redacts = None;
    if event.r#type() == M_ROOM_REDACTION {
        if let Some(value) = event.redacts().filter(|v| !v.is_null()) {
            redacts = Some(if event.room_version.updated_redaction_rules {
                RedactsCopy::TopLevel(value)
            } else {
                RedactsCopy::InContent(value)
            });
        }
    }

    let (mut soft_failed, mut policy_server_spammy) = (false, false);
    if config.include_admin_metadata {
        soft_failed = event.internal_metadata.soft_failed()?;
        policy_server_spammy = event.internal_metadata.policy_server_spammy()?;
    }

    let mut sticky_ttl = None;
    if config.msc4354_enabled {
        sticky_ttl = event
            .locally_sticky_until_ts()?
            .map(|until| until - time_now_ms)
            .filter(|remaining| *remaining > 0);
        if sticky_ttl.is_none() && filter.is_some_and(|filter| filter.sticky_only) {
            return Ok(None);
        }
    }

    Ok(Some(ClientEvent {
        event,
        include_room_id,
        redacts,
        unsigned: ClientUnsigned {
            stored,
            age,
            include_stripped_state: config.include_stripped_room_state,
            transaction_id,
            delay_id,
            soft_failed,
            policy_server_spammy,
            sticky_ttl,
            membership,
            redacted_by: None,
            redacted_because: None,
            module_additions: None,
            relations: None,
        },
    }))
}

impl ClientEvent<'_> {
    /// Top-level keys in `other_fields` that the client v2 shape drops, or
    /// that `serialize` writes itself.
    fn skip_other_field(&self, key: &str) -> bool {
        V2_DROP_KEYS.contains(&key)
            || key == EVENT_ID
            || key == ROOM_ID
            || (key == REDACTS && matches!(self.redacts, Some(RedactsCopy::TopLevel(_))))
    }
}

impl Serialize for ClientEvent<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let parsed = &self.event.parsed_event;
        let common = &parsed.common_fields;
        let mut map = serializer.serialize_map(None)?;

        map.serialize_entry(EVENT_ID, self.event.event_id())?;
        if self.include_room_id {
            map.serialize_entry(ROOM_ID, self.event.room_id())?;
        }
        map.serialize_entry("type", &*common.type_)?;
        map.serialize_entry(SENDER, &*common.sender)?;
        map.serialize_entry("origin_server_ts", &common.origin_server_ts)?;
        if let Some(state_key) = common.state_key.as_deref_opt() {
            map.serialize_entry("state_key", state_key)?;
        }
        match &self.redacts {
            Some(RedactsCopy::InContent(redacts)) => map.serialize_entry(
                CONTENT,
                &ContentWithRedacts {
                    content: &common.content,
                    redacts,
                },
            )?,
            _ => map.serialize_entry(CONTENT, &common.content)?,
        }
        if let Some(RedactsCopy::TopLevel(redacts)) = &self.redacts {
            map.serialize_entry(REDACTS, redacts)?;
        }
        if let EventFormatEnum::VMSC4242(format) = &*parsed.specific_fields {
            map.serialize_entry(event_field::PREV_STATE_EVENTS, &format.prev_state_events)?;
        }
        for (key, value) in &common.other_fields {
            if !self.skip_other_field(key) {
                map.serialize_entry(&**key, value)?;
            }
        }
        map.serialize_entry(UNSIGNED, &self.unsigned)?;
        map.end()
    }
}

/// An old-style redaction's content, with `redacts` copied in.
struct ContentWithRedacts<'a> {
    content: &'a JsonObject,
    redacts: &'a Value,
}

impl Serialize for ContentWithRedacts<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let mut map = serializer.serialize_map(None)?;
        for (key, value) in self.content.iter() {
            if &**key != REDACTS {
                map.serialize_entry(&**key, value)?;
            }
        }
        map.serialize_entry(REDACTS, self.redacts)?;
        map.end()
    }
}

impl ClientUnsigned<'_> {
    /// Whether `serialize` writes `key` itself. Module additions must not
    /// clobber these.
    fn writes(&self, key: &str) -> bool {
        let stored = &self.stored;
        match key {
            unsigned_field::AGE => self.age.is_some(),
            unsigned_field::AGE_TS => {
                self.age.is_none() && stored.persisted_fields.age_ts.is_some()
            }
            unsigned_field::REPLACES_STATE => stored.persisted_fields.replaces_state.is_some(),
            unsigned_field::INVITE_ROOM_STATE => {
                self.include_stripped_state
                    && stored.persisted_fields.invite_room_state.is_some()
            }
            unsigned_field::KNOCK_ROOM_STATE => {
                self.include_stripped_state && stored.persisted_fields.knock_room_state.is_some()
            }
            unsigned_field::PREV_CONTENT => stored.prev_content.is_some(),
            "prev_sender" => stored.prev_sender.is_some(),
            unsigned_field::TRANSACTION_ID => self.transaction_id.is_some(),
            unsigned_field::DELAY_ID => self.delay_id.is_some(),
            unsigned_field::SOFT_FAILED => self.soft_failed,
            unsigned_field::POLICY_SERVER_SPAMMY => self.policy_server_spammy,
            unsigned_field::STICKY_TTL => self.sticky_ttl.is_some(),
            unsigned_field::MEMBERSHIP => self.membership.is_some(),
            unsigned_field::REDACTED_BY => self.redacted_by.is_some(),
            unsigned_field::REDACTED_BECAUSE => self.redacted_because.is_some(),
            unsigned_field::M_RELATIONS => self.relations.is_some(),
            _ => false,
        }
    }
}

impl Serialize for ClientUnsigned<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let stored = &self.stored;
        let persisted = &stored.persisted_fields;
        let mut map = serializer.serialize_map(None)?;

        match self.age {
            Some(age) => map.serialize_entry(unsigned_field::AGE, &age)?,
            None => {
                if let Some(age_ts) = &persisted.age_ts {
                    map.serialize_entry(unsigned_field::AGE_TS, age_ts)?;
                }
            }
        }
        if let Some(v) = &persisted.replaces_state {
            map.serialize_entry(unsigned_field::REPLACES_STATE, v)?;
        }
        if self.include_stripped_state {
            if let Some(v) = &persisted.invite_room_state {
                map.serialize_entry(unsigned_field::INVITE_ROOM_STATE, v)?;
            }
            if let Some(v) = &persisted.knock_room_state {
                map.serialize_entry(unsigned_field::KNOCK_ROOM_STATE, v)?;
            }
        }
        if let Some(v) = &stored.prev_content {
            map.serialize_entry(unsigned_field::PREV_CONTENT, v)?;
        }
        if let Some(v) = &stored.prev_sender {
            map.serialize_entry("prev_sender", v)?;
        }
        if let Some(v) = &self.transaction_id {
            map.serialize_entry(unsigned_field::TRANSACTION_ID, v)?;
        }
        if let Some(v) = &self.delay_id {
            map.serialize_entry(unsigned_field::DELAY_ID, v)?;
        }
        if self.soft_failed {
            map.serialize_entry(unsigned_field::SOFT_FAILED, &true)?;
        }
        if self.policy_server_spammy {
            map.serialize_entry(unsigned_field::POLICY_SERVER_SPAMMY, &true)?;
        }
        if let Some(v) = &self.sticky_ttl {
            map.serialize_entry(unsigned_field::STICKY_TTL, v)?;
        }
        if let Some(v) = self.membership {
            map.serialize_entry(unsigned_field::MEMBERSHIP, v)?;
        }
        if let Some(v) = &self.redacted_by {
            map.serialize_entry(unsigned_field::REDACTED_BY, v)?;
        }
        if let Some(v) = &self.redacted_because {
            map.serialize_entry(unsigned_field::REDACTED_BECAUSE, v)?;
        }
        if let Some(adds) = self.module_additions {
            for (key, value) in adds.iter() {
                if !self.writes(key) {
                    map.serialize_entry(&**key, value)?;
                }
            }
        }
        if let Some(v) = &self.relations {
            map.serialize_entry(unsigned_field::M_RELATIONS, v)?;
        }
        map.end()
    }
}

impl Serialize for ClientRelations<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let mut map = serializer.serialize_map(None)?;
        if let Some(extra) = self.module_extra {
            for (key, value) in extra {
                let ours = match key.as_str() {
                    relation_type::REFERENCE => self.references.is_some(),
                    relation_type::REPLACE => self.replace.is_some(),
                    relation_type::THREAD => self.thread.is_some(),
                    _ => false,
                };
                if !ours {
                    map.serialize_entry(key, value)?;
                }
            }
        }
        if let Some(v) = self.references {
            map.serialize_entry(relation_type::REFERENCE, v)?;
        }
        if let Some(v) = &self.replace {
            map.serialize_entry(relation_type::REPLACE, v)?;
        }
        if let Some(thread) = &self.thread {
            map.serialize_entry(relation_type::THREAD, thread)?;
        }
        map.end()
    }
}

impl Serialize for ClientThread<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let mut map = serializer.serialize_map(Some(3))?;
        map.serialize_entry("latest_event", &self.latest_event)?;
        map.serialize_entry("count", &self.count)?;
        map.serialize_entry("current_user_participated", &self.current_user_participated)?;
        map.end()
    }
}

#[cfg(test)]
mod tests {
    use super::split_field;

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
}
