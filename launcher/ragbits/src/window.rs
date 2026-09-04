//! The date-and-hour window both console listings filter by, in the reader's own calendar.
//!
//! One implementation, because two listings offering the same control and disagreeing about what
//! "the 20th between 09:00 and 17:00" means would be a bug nobody reports and everybody works
//! around.

/// The window a caller named. Every field is optional: an empty string is "unbounded at this end",
/// which is what an operator who has not touched the control means.
pub struct Window<'a> {
    /// `YYYY-MM-DD`, inclusive, in the caller's own calendar.
    pub from: &'a str,
    pub to: &'a str,
    /// `HH:MM`, inclusive, applied *within* each day of the range.
    pub from_hour: &'a str,
    pub to_hour: &'a str,
    /// Minutes to add to UTC to reach the caller's local time. A fixed offset, so a range spanning
    /// a daylight-saving change is off by an hour at one end — which no operator filtering a list
    /// will notice, and the alternative is carrying a timezone database to draw a table.
    pub tz_offset_minutes: i64,
}

impl Window<'_> {
    /// Whether a timestamp falls inside the window: the dates bound which days count, the hours
    /// bound the time of day *within* each of them. "The 20th to the 22nd between 09:00 and 17:00"
    /// is three working days, not one stretch from the 20th at nine to the 22nd at five.
    ///
    /// A row with no readable timestamp is outside every window rather than inside all of them: it
    /// carries no evidence for a filter it would otherwise pass by default.
    pub fn contains(&self, at: &str) -> bool {
        let unbounded = self.from.is_empty()
            && self.to.is_empty()
            && self.from_hour.is_empty()
            && self.to_hour.is_empty();
        if unbounded {
            return true;
        }
        let Some(local) = local_time(at, self.tz_offset_minutes) else {
            return false;
        };
        let day = local.format("%Y-%m-%d").to_string();
        let hour = local.format("%H:%M").to_string();
        if !self.from.is_empty() && day.as_str() < self.from {
            return false;
        }
        if !self.to.is_empty() && day.as_str() > self.to {
            return false;
        }
        if !self.from_hour.is_empty() && hour.as_str() < self.from_hour {
            return false;
        }
        if !self.to_hour.is_empty() && hour.as_str() > self.to_hour {
            return false;
        }
        true
    }
}

/// A stored timestamp read in the caller's local time, or `None` when it is not a timestamp.
fn local_time(at: &str, tz_offset_minutes: i64) -> Option<chrono::NaiveDateTime> {
    let parsed = chrono::DateTime::parse_from_rfc3339(at).ok()?;
    Some(parsed.naive_utc() + chrono::Duration::minutes(tz_offset_minutes))
}
