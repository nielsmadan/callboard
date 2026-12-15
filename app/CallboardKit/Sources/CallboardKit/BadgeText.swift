public enum BadgeText {
    static func total(_ counts: some Sequence<Int>) -> Int {
        counts.reduce(0) { total, count in
            let (sum, overflow) = total.addingReportingOverflow(count)
            return overflow ? .max : sum
        }
    }

    public static func title(_ count: Int) -> String {
        if count <= 0 { "" } else if count > 99 { "99+" } else { String(count) }
    }
}
