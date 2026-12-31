import Foundation

/// On the way home near bedtime: offer to get the bed ready (App/HomePresence.swift notices,
/// App/HeadingHomeOffer.swift asks). Never sets the bed by itself. Pure, tested.
public enum HeadingHome {
    /// How far out "nearly home" is, meters.
    public static let ringMeters: Double = 3000
    static let awayMin: TimeInterval = 20 * 60
    static let beforeBed: TimeInterval = 90 * 60          // the bed holds it for 90 minutes
    static let afterBed: TimeInterval = 3 * 3600
    static let again: TimeInterval = 12 * 3600

    public static let category = "sleepctl.headingHome"
    public static let warmAction = "sleepctl.headingHome.warm"
    public static let coolAction = "sleepctl.headingHome.cool"
    public static let title = "Nearly home"
    public static let body = "Get the bed ready? It holds for 90 minutes."

    /// The dial a pressed button asks for; nil: not one of ours.
    public static func dial(for action: String) -> Int? {
        switch action {
        case warmAction: return BedPrep.warm
        case coolAction: return BedPrep.cool
        default: return nil
        }
    }

    /// `status` nil: the box could not be asked; the last known day still decides.
    public static func shouldOffer(now: Date, leftAt: Date?, lastOffered: Date?, bed: String?,
                                   status: BedStatus?, calendar: Calendar = .current) -> Bool {
        guard let left = leftAt, now.timeIntervalSince(left) >= awayMin else { return false }
        if let last = lastOffered, now.timeIntervalSince(last) < again { return false }
        if let s = status {
            guard BedPrep.shows(info: s.bedPrep, sessionRunning: s.isSessionRunning, away: false),
                  BedPrep.activeDial(s.bedPrep) == nil else { return false }
        }
        guard let at = DayContext.tonight(bed, now: now, calendar: calendar) else {
            let hour: Int = calendar.component(.hour, from: now)
            return hour >= 21 || hour < 2
        }
        let toBed: TimeInterval = at.timeIntervalSince(now)
        return toBed <= beforeBed && toBed >= -afterBed
    }
}
