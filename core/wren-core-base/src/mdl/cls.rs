/*
 * Licensed to the Apache Software Foundation (ASF) under one
 * or more contributor license agreements.  See the NOTICE file
 * distributed with this work for additional information
 * regarding copyright ownership.  The ASF licenses this file
 * to you under the Apache License, Version 2.0 (the
 * "License"); you may not use this file except in compliance
 * with the License.  You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing,
 * software distributed under the License is distributed on an
 * "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
 * KIND, either express or implied.  See the License for the
 * specific language governing permissions and limitations
 * under the License.
 */
use crate::mdl::manifest::{ColumnLevelAccessControl, NormalizedExpr, NormalizedExprType};
use crate::mdl::ColumnLevelOperator;
use std::cmp::Ordering;
use std::fmt::{Display, Formatter};
use std::str::FromStr;

impl ColumnLevelAccessControl {
    /// Evaluate the input against the column level access control.
    /// If the type of the input is different from the type of the value, the result is always false except for NOT_EQUALS.
    pub fn eval(&self, input: &str) -> bool {
        let input_expr = NormalizedExpr::new(input);
        match self.operator {
            ColumnLevelOperator::Equals => input_expr.eq(&self.threshold),
            ColumnLevelOperator::NotEquals => input_expr.neq(&self.threshold),
            ColumnLevelOperator::GreaterThan => input_expr.gt(&self.threshold),
            ColumnLevelOperator::LessThan => input_expr.lt(&self.threshold),
            ColumnLevelOperator::GreaterThanOrEquals => input_expr.gte(&self.threshold),
            ColumnLevelOperator::LessThanOrEquals => input_expr.lte(&self.threshold),
        }
    }
}

impl NormalizedExpr {
    pub fn new(expr: &str) -> Self {
        assert!(!expr.is_empty(), "expr is null or empty");

        if Self::is_string(expr) {
            NormalizedExpr {
                value: expr[1..expr.len() - 1].to_string(),
                data_type: NormalizedExprType::String,
            }
        } else {
            NormalizedExpr {
                value: expr.to_string(),
                data_type: NormalizedExprType::Numeric,
            }
        }
    }

    fn is_string(expr: &str) -> bool {
        expr.starts_with("'") && expr.ends_with("'")
    }

    fn eq(&self, other: &Self) -> bool {
        if self.data_type != other.data_type {
            return false;
        }
        match self.data_type {
            NormalizedExprType::String => self.value == other.value,
            NormalizedExprType::Numeric => match self.numeric_cmp(other) {
                Some(ordering) => ordering == Ordering::Equal,
                // Deliberate: if either side is not a plain decimal, fall back to
                // exact string equality, as EQUALS/NOT_EQUALS did before.
                None => self.value == other.value,
            },
        }
    }

    fn neq(&self, other: &Self) -> bool {
        !self.eq(other)
    }

    fn gt(&self, other: &Self) -> bool {
        if self.data_type != other.data_type {
            return false;
        }
        match self.data_type {
            NormalizedExprType::String => self.value > other.value,
            NormalizedExprType::Numeric => self.numeric_cmp(other) == Some(Ordering::Greater),
        }
    }

    fn lt(&self, other: &Self) -> bool {
        if self.data_type != other.data_type {
            return false;
        }
        match self.data_type {
            NormalizedExprType::String => self.value < other.value,
            NormalizedExprType::Numeric => self.numeric_cmp(other) == Some(Ordering::Less),
        }
    }

    /// Compare two numeric values exactly by their decimal value, so `1.0`
    /// equals `1`. Returns `None` if either side is not a plain decimal.
    fn numeric_cmp(&self, other: &Self) -> Option<Ordering> {
        let lhs = Decimal::parse(&self.value)?;
        let rhs = Decimal::parse(&other.value)?;
        Some(lhs.cmp(&rhs))
    }

    fn gte(&self, other: &Self) -> bool {
        self.gt(other) || self.eq(other)
    }

    fn lte(&self, other: &Self) -> bool {
        self.lt(other) || self.eq(other)
    }
}

/// A decimal number in the form `[+-]?digits[.digits]`, compared exactly
/// without going through `f64`. `inf`, `NaN` and exponent forms are rejected.
#[derive(Debug, PartialEq, Eq)]
struct Decimal<'a> {
    negative: bool,
    /// Integer digits without leading zeros.
    integer: &'a str,
    /// Fraction digits without trailing zeros.
    fraction: &'a str,
}

impl<'a> Decimal<'a> {
    fn parse(value: &'a str) -> Option<Self> {
        let (negative, digits) = match value.as_bytes().first()? {
            b'-' => (true, &value[1..]),
            b'+' => (false, &value[1..]),
            _ => (false, value),
        };
        let (integer, fraction) = match digits.split_once('.') {
            Some((integer, fraction)) => (integer, Some(fraction)),
            None => (digits, None),
        };
        let is_digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
        if !is_digits(integer) || fraction.is_some_and(|f| !is_digits(f)) {
            return None;
        }
        let integer = integer.trim_start_matches('0');
        let fraction = fraction.unwrap_or_default().trim_end_matches('0');
        Some(Decimal {
            // `-0` and `-0.0` are zero, not negative.
            negative: negative && !(integer.is_empty() && fraction.is_empty()),
            integer,
            fraction,
        })
    }

    fn cmp_magnitude(&self, other: &Self) -> Ordering {
        self.integer
            .len()
            .cmp(&other.integer.len())
            .then_with(|| self.integer.cmp(other.integer))
            .then_with(|| self.fraction.cmp(other.fraction))
    }
}

impl Ord for Decimal<'_> {
    fn cmp(&self, other: &Self) -> Ordering {
        match (self.negative, other.negative) {
            (false, true) => Ordering::Greater,
            (true, false) => Ordering::Less,
            (false, false) => self.cmp_magnitude(other),
            (true, true) => other.cmp_magnitude(self),
        }
    }
}

impl PartialOrd for Decimal<'_> {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Display for NormalizedExpr {
    fn fmt(&self, f: &mut Formatter<'_>) -> std::fmt::Result {
        match self.data_type {
            NormalizedExprType::String => write!(f, "'{}'", self.value),
            NormalizedExprType::Numeric => write!(f, "{}", self.value),
        }
    }
}

impl FromStr for NormalizedExpr {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        Ok(NormalizedExpr::new(s))
    }
}

#[cfg(test)]
mod test {
    use crate::mdl::manifest::ColumnLevelAccessControl;
    use crate::mdl::{ColumnLevelOperator, NormalizedExpr, SessionProperty};

    #[test]
    #[should_panic(expected = "expr is null or empty")]
    fn test_normalized_expr_with_empty_str() {
        NormalizedExpr::new("");
    }

    fn clac(operator: ColumnLevelOperator, threshold: &str) -> ColumnLevelAccessControl {
        ColumnLevelAccessControl {
            name: "test".to_string(),
            required_properties: vec![SessionProperty::new("p".to_string(), true, None)],
            operator,
            threshold: NormalizedExpr::new(threshold),
        }
    }

    #[test]
    fn test_clac_eval_numeric() {
        assert!(clac(ColumnLevelOperator::Equals, "1").eval("1"));
        assert!(clac(ColumnLevelOperator::NotEquals, "1").eval("2"));
        assert!(clac(ColumnLevelOperator::GreaterThan, "1").eval("2"));
        assert!(clac(ColumnLevelOperator::LessThan, "1").eval("-1"));
        assert!(clac(ColumnLevelOperator::GreaterThanOrEquals, "1").eval("1"));
        assert!(clac(ColumnLevelOperator::LessThanOrEquals, "1").eval("1"));
    }

    #[test]
    fn test_clac_eval_numeric_by_value() {
        // `1.0` is numerically equal to the threshold `1`.
        assert!(clac(ColumnLevelOperator::Equals, "1").eval("1.0"));
        assert!(!clac(ColumnLevelOperator::NotEquals, "1").eval("1.0"));
        assert!(!clac(ColumnLevelOperator::GreaterThan, "1").eval("1.0"));
        assert!(!clac(ColumnLevelOperator::LessThan, "1").eval("1.0"));
        assert!(clac(ColumnLevelOperator::GreaterThanOrEquals, "1").eval("1.0"));
        assert!(clac(ColumnLevelOperator::LessThanOrEquals, "1").eval("1.0"));

        assert!(clac(ColumnLevelOperator::Equals, "-0").eval("0.00"));
        assert!(clac(ColumnLevelOperator::Equals, "+10.50").eval("010.5"));
        assert!(clac(ColumnLevelOperator::GreaterThan, "9.9").eval("10"));
        assert!(clac(ColumnLevelOperator::GreaterThan, "0.5").eval("0.51"));
        assert!(clac(ColumnLevelOperator::LessThan, "-1").eval("-1.5"));
        assert!(clac(ColumnLevelOperator::LessThan, "0").eval("-0.1"));
    }

    #[test]
    fn test_clac_eval_numeric_exact() {
        // Distinct values beyond f64 precision must not compare equal.
        let (threshold, input) = ("9007199254740992", "9007199254740993");
        assert!(!clac(ColumnLevelOperator::Equals, threshold).eval(input));
        assert!(clac(ColumnLevelOperator::NotEquals, threshold).eval(input));
        assert!(clac(ColumnLevelOperator::GreaterThan, threshold).eval(input));
        assert!(!clac(ColumnLevelOperator::LessThan, threshold).eval(input));

        assert!(!clac(ColumnLevelOperator::Equals, "0.1").eval("0.10000000000000000001"));
        assert!(clac(ColumnLevelOperator::GreaterThan, "0.1").eval("0.10000000000000000001"));
    }

    #[test]
    fn test_clac_eval_numeric_not_a_number() {
        // A non-numeric value never satisfies an ordering comparison.
        for input in ["admin", "inf", "Infinity", "NaN", "1e400", "1.", ".5", "1 "] {
            for (operator, expected) in [
                (ColumnLevelOperator::GreaterThan, false),
                (ColumnLevelOperator::GreaterThanOrEquals, false),
                (ColumnLevelOperator::Equals, false),
                (ColumnLevelOperator::NotEquals, true),
            ] {
                let actual = clac(operator, "100").eval(input);
                assert_eq!(actual, expected, "{operator:?} 100 with {input}");
            }
        }
        assert!(!clac(ColumnLevelOperator::LessThan, "100").eval("-inf"));
        assert!(!clac(ColumnLevelOperator::LessThanOrEquals, "100").eval("-Infinity"));
    }

    #[test]
    fn test_clac_eval_string() {
        assert!(clac(ColumnLevelOperator::Equals, "'b'").eval("'b'"));
        assert!(clac(ColumnLevelOperator::NotEquals, "'b'").eval("'B'"));
        assert!(clac(ColumnLevelOperator::GreaterThan, "'b'").eval("'c'"));
        assert!(clac(ColumnLevelOperator::LessThan, "'b'").eval("'a'"));
        assert!(clac(ColumnLevelOperator::GreaterThanOrEquals, "'b'").eval("'b'"));
        assert!(clac(ColumnLevelOperator::LessThanOrEquals, "'b'").eval("'b'"));
    }

    #[test]
    fn test_clac_eval_type_mismatch() {
        // mismatched types: always false except NotEquals
        assert!(!clac(ColumnLevelOperator::Equals, "1").eval("'1'"));
        assert!(clac(ColumnLevelOperator::NotEquals, "1").eval("'1'"));
        assert!(!clac(ColumnLevelOperator::GreaterThan, "1").eval("'1'"));
        assert!(!clac(ColumnLevelOperator::LessThan, "1").eval("'1'"));
        assert!(!clac(ColumnLevelOperator::GreaterThanOrEquals, "1").eval("'1'"));
        assert!(!clac(ColumnLevelOperator::LessThanOrEquals, "1").eval("'1'"));
    }
}
