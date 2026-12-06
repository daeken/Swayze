//! The primitive branch of ToPropertyKey. No String allocation, object
//! coercion, integer-index shortcut, normalization or UTF-8 round trip.

use crate::number_format;

use super::*;

impl Execution<'_, '_> {
    pub(super) fn computed_receiver(
        &self,
        site: DotSite,
        receiver: Operand,
    ) -> Result<ObjectId, Stop> {
        // GetValue/PutValue checks the base before converting the raw key.
        // The key expression has already run, and PutValue is after the RHS.
        if !parser::is_computed_site(site.index) {
            return Err(EvalError::InvalidScript.into());
        }
        if matches!(receiver, Operand::Scalar(Value::Null | Value::Undefined)) {
            return Err(Stop::Automatic(abrupt::Automatic::TypeError, site.span));
        }
        self.object_receiver(receiver)?
            .ok_or_else(|| unsupported_property(site.span, PropertyFault::PrimitiveReceiver))
    }

    pub(super) fn computed_key<'b>(
        &self,
        site: DotSite,
        key: Operand,
        source: TransientStrings<'_>,
        storage: &'b mut [u16; MAX_DOT_KEY_UNITS],
        work: &mut Work,
    ) -> Result<&'b [u16], Stop> {
        let charge = |work: &mut Work, n| {
            work.charge(n)
                .map_err(|error| property_stop(error, site.span))
        };
        let ascii = match key {
            Operand::Scalar(Value::Number(value)) => {
                // A fixed deterministic debit for the bounded binary64 renderer.
                charge(work, 1 + number_format::MAX_UNITS)?;
                let out = storage
                    .first_chunk_mut::<{ number_format::MAX_UNITS }>()
                    .ok_or(EvalError::InvalidScript)?;
                return Ok(number_format::format_bits(value.to_bits(), out));
            }
            Operand::Scalar(Value::Boolean(true)) => &b"true"[..],
            Operand::Scalar(Value::Boolean(false)) => &b"false"[..],
            Operand::Scalar(Value::Null) => &b"null"[..],
            Operand::Scalar(Value::Undefined) => &b"undefined"[..],
            Operand::String(string) => {
                let units = string
                    .get(source.with_retained(self.retained_units()))
                    .ok_or(EvalError::InvalidScript)?;
                let out = storage.get_mut(..units.len()).ok_or(Stop::Engine(
                    EngineFault::ComputedKeyLimitExceeded { span: site.span },
                ))?;
                // Snapshot to stack storage before mutable heap/arena access.
                // Any permanent key bytes are staged by the row edit only.
                charge(work, 1 + units.len())?;
                out.copy_from_slice(units);
                return Ok(out);
            }
            Operand::Function(_) | Operand::Object(_) => {
                self.object_receiver(key)?;
                return Err(unsupported_property(
                    site.span,
                    PropertyFault::ObjectKeyConversion,
                ));
            }
        };
        charge(work, 1 + ascii.len())?;
        let out = &mut storage[..ascii.len()];
        for (unit, &byte) in out.iter_mut().zip(ascii) {
            *unit = u16::from(byte);
        }
        Ok(out)
    }

    #[allow(clippy::too_many_arguments)] // Reservation hooks for transaction tests.
    pub(super) fn put_computed_with(
        &mut self,
        site: DotSite,
        receiver: Operand,
        key: Operand,
        rhs: Operand,
        source: TransientStrings<'_>,
        reserve_row: impl for<'a> FnOnce(
            object_heap::RowEdit<'a>,
        )
            -> Result<object_heap::ReservedEdit<'a>, InstantiateError>,
        reserve_append: impl for<'a, 's> FnOnce(
            arena_append::AppendPlan<'a, 's>,
        )
            -> Result<arena_append::ReservedAppend<'a, 's>, Stop>,
    ) -> Result<(), Stop> {
        let object = self.computed_receiver(site, receiver)?;
        let mut storage = [0; MAX_DOT_KEY_UNITS];
        let mut work = self.property_work;
        let key = self.computed_key(site, key, source, &mut storage, &mut work)?;
        self.put_property_with(
            site,
            object,
            key,
            rhs,
            source,
            work,
            reserve_row,
            reserve_append,
        )
    }
}
