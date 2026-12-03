//! Exact ECMAScript Number kernels, independent of Realm state.
//!
//! A native caller must perform the existing metered ToNumber conversion
//! first. These functions neither convert operands nor implement object coercion.

pub(super) fn abs(x: f64) -> f64 {
    x.abs()
}

pub(super) fn sign(x: f64) -> f64 {
    if x == 0.0 || x.is_nan() {
        x
    } else {
        1.0_f64.copysign(x)
    }
}

pub(super) fn trunc(x: f64) -> f64 {
    x.trunc()
}

pub(super) fn round(x: f64) -> f64 {
    let integral = trunc(x);
    if x == integral || x.is_nan() {
        return x;
    }
    // Nonintegers are finite with magnitude < 2^52. Subtraction is exact:
    // either the integral part is zero or its magnitude is within a factor
    // of two of x's. Adding 0.5 directly to x could round across a tie.
    let fraction = x - integral;
    if fraction >= 0.5 {
        integral + 1.0
    } else if fraction < -0.5 {
        integral - 1.0
    } else {
        // Includes the negative half tie at -0.5 and preserves its -0.
        integral
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn same_number(actual: f64, expected: f64) {
        if expected.is_nan() {
            assert!(actual.is_nan(), "expected NaN, got {actual}");
        } else {
            assert_eq!(
                actual.to_bits(),
                expected.to_bits(),
                "expected {expected:?}, got {actual:?}"
            );
        }
    }

    #[test]
    fn nonfinite_and_signed_zero() {
        for op in [abs, sign, trunc, round] {
            same_number(op(f64::NAN), f64::NAN);
            same_number(op(-f64::NAN), f64::NAN);
            same_number(op(0.0), 0.0);
        }
        same_number(abs(-0.0), 0.0);
        same_number(abs(f64::NEG_INFINITY), f64::INFINITY);
        same_number(abs(f64::INFINITY), f64::INFINITY);
        same_number(sign(f64::NEG_INFINITY), -1.0);
        same_number(sign(f64::INFINITY), 1.0);
        for op in [sign, trunc, round] {
            same_number(op(-0.0), -0.0);
        }
        for op in [trunc, round] {
            same_number(op(f64::NEG_INFINITY), f64::NEG_INFINITY);
            same_number(op(f64::INFINITY), f64::INFINITY);
        }
    }

    #[test]
    fn finite_input_classes() {
        let subnormal = f64::from_bits(1);
        for x in [subnormal, f64::MIN_POSITIVE, 0.25, 1.75, f64::MAX] {
            same_number(abs(-x), x);
            same_number(abs(x), x);
            same_number(sign(-x), -1.0);
            same_number(sign(x), 1.0);
        }
        for (x, integer) in [
            (subnormal, 0.0),
            (f64::MIN_POSITIVE, 0.0),
            (0.75, 0.0),
            (1.75, 1.0),
            (4_503_599_627_370_495.5, 4_503_599_627_370_495.0),
            (f64::MAX, f64::MAX),
        ] {
            same_number(trunc(x), integer);
            same_number(trunc(-x), -integer);
        }
        same_number(round(subnormal), 0.0);
        same_number(round(-subnormal), -0.0);
        same_number(round(f64::MAX), f64::MAX);
        same_number(round(-f64::MAX), -f64::MAX);
    }

    #[test]
    fn round_at_and_adjacent_to_half_ties() {
        // Cover each fractional binade where half-integers are representable,
        // including the wide spacing immediately below +/-2^52.
        let integers = [0.0, 1.0].into_iter().chain((1..52).flat_map(|exponent| {
            let power = (1_u64 << exponent) as f64;
            [power, 2.0 * power - 1.0]
        }));
        for lower in integers {
            let upper = lower + 1.0;
            let tie = lower + 0.5;
            same_number(round(tie.next_down()), lower);
            same_number(round(tie), upper);
            same_number(round(tie.next_up()), upper);
            same_number(round(-tie.next_up()), -upper);
            same_number(round(-tie), -lower);
            same_number(round(-tie.next_down()), -lower);
        }
    }
}
