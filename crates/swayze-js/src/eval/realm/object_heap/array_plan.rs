//! Private Array exotic arithmetic and precommit planning (ECMA-262, 2025).
//!
//! The future heap adapter supplies already-coerced keys and a normalized
//! descriptor. It must authenticate owner, head/count/next links, unique own
//! keys and the actual length row; exclude inherited, dead and private rows.
//! A shrink consumes a bounded snapshot in head-to-tail order, with no guest
//! calls or mutation between the snapshot and publication. No object or row
//! allocation happens here. A plan with `accepted == false` may deliberately
//! include deletions and a length write; an engine planning error never does.

use super::{InstantiateError, ROW_LIMIT, Work};

// Match the current heap's live own-row limit (currently inline).
const OWN_LIMIT: usize = 64;
const _: () = assert!(OWN_LIMIT == u64::BITS as usize && ROW_LIMIT <= u16::MAX as usize);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Index(u32);

impl Index {
    fn checked(value: u32) -> Option<Self> {
        (value != u32::MAX).then_some(Self(value))
    }

    // Compare ASCII decimal code units directly; there is no ToPropertyKey,
    // UTF-16 normalization or numeric-string coercion in this layer.
    fn from_key(key: &[u16], work: &mut Work) -> Result<Option<Self>, InstantiateError> {
        work.charge(1)?;
        if !(1..=10).contains(&key.len()) {
            return Ok(None);
        }
        work.charge(key.len())?;
        if key.len() > 1 && key[0] == u16::from(b'0') {
            return Ok(None);
        }
        let mut value = 0u32;
        for &unit in key {
            let Some(digit @ 0..=9) = unit.checked_sub(u16::from(b'0')) else {
                return Ok(None);
            };
            let Some(next) = value
                .checked_mul(10)
                .and_then(|n| n.checked_add(u32::from(digit)))
            else {
                return Ok(None);
            };
            value = next;
        }
        Ok(Self::checked(value))
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Length(u32);

#[derive(Debug, PartialEq, Eq)]
struct InvalidLength; // language RangeError, not a planning/engine fault

impl Length {
    // The caller performs ToUint32 and then ToNumber, independently, before
    // sampling the old descriptor. Comparing both results preserves their
    // observable ordering and handles -0 (stored as uint32 zero).
    fn check(uint32: u32, number: f64) -> Result<Self, InvalidLength> {
        if f64::from(uint32) == number {
            Ok(Self(uint32))
        } else {
            Err(InvalidLength)
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct LengthState {
    value: Length,
    writable: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum IndexIntent {
    Refuse,
    Define { grow_to: Option<Length> },
}

// Ordinary own definition still has to succeed (e.g. descriptor/extensibility
// checks). Only on success does the caller publish the index and optional
// length write together. Ordinary Set's inherited checks precede this path.
fn index_intent(old: LengthState, index: Index) -> IndexIntent {
    if index.0 < old.value.0 {
        IndexIntent::Define { grow_to: None }
    } else if old.writable {
        IndexIntent::Define {
            grow_to: Some(Length(index.0 + 1)),
        }
    } else {
        IndexIntent::Refuse
    }
}

#[derive(Clone, Copy)]
enum PatchKind {
    // Generic and data descriptors share this path with absent fields as None.
    Data {
        value: Option<Length>,
        writable: Option<bool>,
    },
    Accessor,
}

#[derive(Clone, Copy)]
struct LengthPatch {
    kind: PatchKind,
    enumerable: Option<bool>,
    configurable: Option<bool>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum LengthIntent {
    Direct {
        old: LengthState,
        after: LengthState,
        accepted: bool,
    },
    Shrink {
        old: LengthState,
        requested: LengthState,
    },
}

fn length_intent(old: LengthState, patch: LengthPatch) -> LengthIntent {
    let refused = LengthIntent::Direct {
        old,
        after: old,
        accepted: false,
    };
    let PatchKind::Data { value, writable } = patch.kind else {
        return refused;
    };
    if patch.enumerable == Some(true) || patch.configurable == Some(true) {
        return refused;
    }
    let after = LengthState {
        value: value.unwrap_or(old.value),
        writable: writable.unwrap_or(old.writable),
    };
    if !old.writable && after != old {
        return refused;
    }
    if after.value.0 < old.value.0 {
        LengthIntent::Shrink {
            old,
            requested: after,
        }
    } else {
        LengthIntent::Direct {
            old,
            after,
            accepted: true,
        }
    }
}

#[derive(Clone, Copy)]
enum RowKind {
    Length,
    Other,
    Index { key: Index, configurable: bool },
}

#[derive(Clone, Copy)]
struct OwnRow {
    id: u16,
    kind: RowKind,
}

#[derive(Debug, PartialEq, Eq)]
struct LengthPlan {
    accepted: bool,
    after: LengthState,
    // Bit N means unlink the snapshot row at position N, not row ID N.
    remove: u64,
    write_length: bool,
}

impl LengthPlan {
    fn publication_work(&self) -> usize {
        // One relink per contiguous run (owner head or predecessor), one
        // owner count write if any removal, and at most one length-row write.
        // This does not clear/reuse unreachable physical rows. The adapter
        // additionally pays for acquiring/authenticating its snapshot and for
        // any staging needed to turn this mask into concrete relink edits.
        let runs = (self.remove & !(self.remove << 1)).count_ones() as usize;
        runs + usize::from(self.remove != 0) + usize::from(self.write_length)
    }
}

impl LengthIntent {
    // Work is passed by value so neither the edits nor their debit need be
    // committed until the adapter has reserved any other resources.
    fn plan(self, rows: &[OwnRow], mut work: Work) -> Result<(LengthPlan, Work), InstantiateError> {
        let plan = match self {
            Self::Direct {
                old,
                after,
                accepted,
            } => LengthPlan {
                accepted,
                after,
                remove: 0,
                write_length: after != old,
            },
            Self::Shrink { old, requested } => {
                if rows.len() > OWN_LIMIT {
                    return Err(InstantiateError::PropertyLimitExceeded);
                }
                // Two bounded passes over live rows, independent of the
                // length gap. Charge before inspecting the snapshot.
                work.charge(2 * rows.len())?;
                let mut previous = ROW_LIMIT;
                let mut length_rows = 0;
                let mut highest_blocker = None::<u32>;
                for row in rows {
                    let id = usize::from(row.id);
                    if id >= previous {
                        return Err(InstantiateError::InvalidScript);
                    }
                    previous = id;
                    match row.kind {
                        RowKind::Length => length_rows += 1,
                        RowKind::Index { key, configurable } => {
                            if key.0 >= old.value.0 {
                                return Err(InstantiateError::InvalidScript);
                            }
                            if !configurable && key.0 >= requested.value.0 {
                                highest_blocker = Some(
                                    highest_blocker.map_or(key.0, |highest| highest.max(key.0)),
                                );
                            }
                        }
                        RowKind::Other => (),
                    }
                }
                if length_rows != 1 {
                    return Err(InstantiateError::InvalidScript);
                }
                // The highest blocker is the first failure in descending
                // numeric order, regardless of insertion/chain order.
                let after = LengthState {
                    value: highest_blocker.map_or(requested.value, |i| Length(i + 1)),
                    writable: requested.writable,
                };
                let mut remove = 0u64;
                for (position, row) in rows.iter().enumerate() {
                    if let RowKind::Index { key, .. } = row.kind
                        && key.0 >= after.value.0
                    {
                        remove |= 1u64 << position;
                    }
                }
                LengthPlan {
                    accepted: highest_blocker.is_none(),
                    after,
                    remove,
                    write_length: after != old,
                }
            }
        };
        work.charge(plan.publication_work())?;
        Ok((plan, work))
    }
}

fn state(value: u32, writable: bool) -> LengthState {
    LengthState {
        value: Length(value),
        writable,
    }
}

fn patch(value: Option<u32>, writable: Option<bool>) -> LengthPatch {
    LengthPatch {
        kind: PatchKind::Data {
            value: value.map(Length),
            writable,
        },
        enumerable: None,
        configurable: None,
    }
}

fn index_row(id: u16, value: u32, configurable: bool) -> OwnRow {
    OwnRow {
        id,
        kind: RowKind::Index {
            key: Index::checked(value).unwrap(),
            configurable,
        },
    }
}

fn length_row(id: u16) -> OwnRow {
    OwnRow {
        id,
        kind: RowKind::Length,
    }
}

#[test]
fn canonical_utf16_index_and_exact_key_debits() {
    for (text, want) in [
        ("0", Some(0)),
        ("9", Some(9)),
        ("10", Some(10)),
        ("2147483648", Some(2147483648)),
        ("4294967294", Some(u32::MAX - 1)),
        ("4294967295", None),
        ("4294967296", None),
        ("9999999999", None),
        ("10000000000", None),
        ("", None),
        ("00", None),
        ("01", None),
        ("-0", None),
        ("+1", None),
        ("1.0", None),
        ("1e0", None),
        (" 1", None),
        ("1\0", None),
        ("１", None),
        ("١", None),
    ] {
        let key: Vec<_> = text.encode_utf16().collect();
        let debit = 1 + if key.len() <= 10 { key.len() } else { 0 };
        let mut work = Work(debit);
        assert_eq!(Index::from_key(&key, &mut work), Ok(want.map(Index)));
        assert_eq!(work.0, 0);
        assert_eq!(
            Index::from_key(&key, &mut Work(debit - 1)),
            Err(InstantiateError::WorkLimitExceeded)
        );
    }
    assert_eq!(Index::from_key(&[0xD800], &mut Work(2)), Ok(None));
}

#[test]
fn normalized_numeric_length_compares_both_conversion_results() {
    assert_eq!(Length::check(0, -0.0), Ok(Length(0)));
    assert_eq!(Length::check(1, 1.0), Ok(Length(1)));
    assert_eq!(Length::check(u32::MAX, 4294967295.0), Ok(Length(u32::MAX)));
    for (uint32, number) in [
        (0, f64::NAN),
        (0, f64::INFINITY),
        (0, f64::NEG_INFINITY),
        (0, -0.5),
        (u32::MAX, -1.0),
        (1, 1.5),
        (0, 4294967296.0),
        (1, 4294967297.0),
        (1, 2.0), // successive observable conversions need not agree
    ] {
        assert_eq!(Length::check(uint32, number), Err(InvalidLength));
    }
}

#[test]
fn index_growth_is_conditional_and_max_index_fits_max_length() {
    let highest = Index::checked(u32::MAX - 1).unwrap();
    assert_eq!(Index::checked(u32::MAX), None);
    assert_eq!(
        index_intent(state(0, true), highest),
        IndexIntent::Define {
            grow_to: Some(Length(u32::MAX)),
        }
    );
    assert_eq!(index_intent(state(0, false), highest), IndexIntent::Refuse);
    assert_eq!(
        index_intent(state(u32::MAX, false), highest),
        IndexIntent::Define { grow_to: None }
    );
    assert_eq!(
        index_intent(state(1, false), Index(0)),
        IndexIntent::Define { grow_to: None }
    );
    assert_eq!(index_intent(state(1, false), Index(1)), IndexIntent::Refuse);
}

#[test]
fn length_descriptor_direct_validation_and_irreversible_lock() {
    let open = state(7, true);
    let locked = state(7, false);
    for (old, change, accepted, after) in [
        (open, patch(None, None), true, open),
        (open, patch(None, Some(false)), true, locked),
        (
            open,
            patch(Some(u32::MAX), None),
            true,
            state(u32::MAX, true),
        ),
        (open, patch(Some(8), Some(false)), true, state(8, false)),
        (locked, patch(None, Some(true)), false, locked),
        (locked, patch(Some(8), None), false, locked),
        (locked, patch(Some(6), None), false, locked),
        (locked, patch(Some(7), Some(false)), true, locked),
        (
            open,
            LengthPatch {
                enumerable: Some(true),
                ..patch(None, None)
            },
            false,
            open,
        ),
        (
            open,
            LengthPatch {
                configurable: Some(true),
                ..patch(Some(1), None)
            },
            false,
            open,
        ),
        (
            locked,
            LengthPatch {
                enumerable: Some(false),
                configurable: Some(false),
                ..patch(None, None)
            },
            true,
            locked,
        ),
        (
            open,
            LengthPatch {
                kind: PatchKind::Accessor,
                ..patch(None, None)
            },
            false,
            open,
        ),
    ] {
        let write_length = after != old;
        let (plan, remaining) = length_intent(old, change)
            .plan(&[], Work(usize::from(write_length)))
            .unwrap();
        assert_eq!(
            plan,
            LengthPlan {
                accepted,
                after,
                remove: 0,
                write_length
            }
        );
        assert_eq!(remaining.0, 0);
        if write_length {
            assert!(matches!(
                length_intent(old, change).plan(&[], Work(0)),
                Err(InstantiateError::WorkLimitExceeded)
            ));
        }
    }
}

#[test]
fn sparse_shrink_removes_only_own_indices_and_debits_relink_runs() {
    let rows = [
        index_row(80, u32::MAX - 1, true),
        index_row(70, 4, true),
        OwnRow {
            id: 50,
            kind: RowKind::Other,
        }, // e.g. the non-index 4294967295
        index_row(42, 0, false),
        index_row(39, 2, true),
        length_row(30),
    ];
    let intent = length_intent(state(u32::MAX, true), patch(Some(2), Some(false)));
    let (plan, remaining) = intent.plan(&rows, Work(16)).unwrap();
    assert_eq!(
        (plan.accepted, plan.after, plan.remove),
        (true, state(2, false), 0b010011)
    );
    assert!(plan.write_length);
    assert_eq!(plan.publication_work(), 4);
    assert_eq!(remaining.0, 0);
    assert!(matches!(
        intent.plan(&rows, Work(15)),
        Err(InstantiateError::WorkLimitExceeded)
    ));
    assert!(matches!(
        intent.plan(&rows, Work(11)),
        Err(InstantiateError::WorkLimitExceeded)
    ));

    // The largest gap with no live element costs just the length row's scans
    // and write, exactly as for a shrink by one on this same sparse shape.
    for from in [1, u32::MAX] {
        let (plan, work) = length_intent(state(from, true), patch(Some(0), None))
            .plan(&[length_row(0)], Work(3))
            .unwrap();
        assert_eq!(
            (plan.accepted, plan.after, plan.remove, work.0),
            (true, state(0, true), 0, 0)
        );
    }
}

#[test]
fn highest_blocker_commits_partial_failure_with_or_without_requested_lock() {
    // Chain order does not identify the first descending numeric failure.
    let rows = [
        index_row(9, 9, true),
        index_row(8, 3, false),
        index_row(7, 4, true),
        index_row(6, 6, false),
        index_row(5, 1, true),
        index_row(4, 8, true),
        length_row(0),
    ];
    for (writable, after) in [(None, state(7, true)), (Some(false), state(7, false))] {
        let (plan, work) = length_intent(state(10, true), patch(Some(1), writable))
            .plan(&rows, Work(18))
            .unwrap();
        assert_eq!(
            plan,
            LengthPlan {
                accepted: false,
                after,
                remove: 0b0100001,
                write_length: true
            }
        );
        assert_eq!(work.0, 0);
    }
    // Blocked at oldLen-1: no deletion or length change, but the lock still
    // commits if requested (and no write debit otherwise).
    let top = [index_row(9, u32::MAX - 1, false), length_row(0)];
    for writable in [None, Some(false)] {
        let lock = writable.is_some();
        let (plan, left) = length_intent(state(u32::MAX, true), patch(Some(0), writable))
            .plan(&top, Work(4 + usize::from(lock)))
            .unwrap();
        assert_eq!(
            plan,
            LengthPlan {
                accepted: false,
                after: state(u32::MAX, !lock),
                remove: 0,
                write_length: lock
            }
        );
        assert_eq!(left.0, 0);
    }
}

#[test]
fn shrink_row_cap_high_bit_and_invalid_snapshot() {
    let mut rows = [length_row(0); OWN_LIMIT];
    for (i, row) in rows.iter_mut().enumerate() {
        *row = OwnRow {
            id: (ROW_LIMIT - 1 - i) as u16,
            kind: RowKind::Other,
        };
    }
    rows[0].kind = RowKind::Length;
    rows[OWN_LIMIT - 1].kind = index_row(0, 0, true).kind;
    let intent = length_intent(state(1, true), patch(Some(0), None));
    let (plan, remaining) = intent.plan(&rows, Work(131)).unwrap();
    assert_eq!(
        (plan.remove, plan.publication_work(), remaining.0),
        (1 << 63, 3, 0)
    );
    assert!(matches!(
        intent.plan(&[length_row(0); OWN_LIMIT + 1], Work(0)),
        Err(InstantiateError::PropertyLimitExceeded)
    ));
    for bad in [
        &[][..],
        &[length_row(1), length_row(0)],
        &[length_row(0), index_row(0, 0, true)],
        &[length_row(0), index_row(1, 0, true)],
        &[index_row(1, 1, true), length_row(0)],
        &[length_row(ROW_LIMIT as u16)],
    ] {
        assert!(matches!(
            intent.plan(bad, Work(128)),
            Err(InstantiateError::InvalidScript)
        ));
    }
}
