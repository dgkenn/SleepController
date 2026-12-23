import Foundation
import Observation

/// The Bed tab's "Split sides" card: the box's GET /bed/sides, your changes shown at once and
/// sent 0.7 s after the last tap (latest wins), put back if they do not reach the box.
@MainActor
@Observable
final class SidesModel {
    /// The box's last reply.
    var reply: SidesReply?
    /// An older box without /bed/sides (404): the row says so and stays still.
    var missing = false
    /// Changes shown but not confirmed by the box yet.
    var pending = SidesPatch()
    /// "Didn't reach the bed": what to send again with Retry.
    var failure: String?
    private var failedPatch = SidesPatch()
    private var inFlight = false
    private var again = false
    /// Counts your changes and the box's answers to them: a poll that began before one is old news.
    private var changes = 0
    private var debounce: Task<Void, Never>?
    private let api = APIClient.shared

    var shown: SidesShown { SplitSides.shown(reply: reply, pending: pending) }

    /// Something is on its way to the box.
    var sending: Bool { inFlight || !pending.isEmpty }

    func refresh() async {
        let began: Int = changes
        do {
            let r = try await api.sides()
            missing = false
            // asked before your change, answered after it: it would show the old setting again
            guard began == changes, !inFlight else { return }
            if r != reply { reply = r }
        } catch let e as APIError {
            if case .http(let code, _) = e, code == 404 { missing = true }
        } catch {
            // a dropped poll keeps what was last shown
        }
    }

    /// A change: shown at once, sent after a short wait for more taps.
    func change(_ p: SidesPatch) {
        guard !p.isEmpty else { return }
        changes += 1
        pending = pending.merged(with: p)
        failure = nil
        debounce?.cancel()
        let wait: Double = (p.touchesTemperature() && p.split == nil) ? SplitSides.debounceS : 0.05
        debounce = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(wait * 1_000_000_000))
            guard !Task.isCancelled else { return }
            await self?.flush()
        }
    }

    func retry() {
        let p: SidesPatch = failedPatch
        failedPatch = SidesPatch()
        change(p)
    }

    /// Sends everything unconfirmed. The body is absolute (values, not steps), so sending it
    /// again after a lost answer is safe; a retry always carries the newest values.
    private func flush() async {
        guard !inFlight else { again = true; return }
        guard !pending.isEmpty else { return }
        inFlight = true
        var attempt = 0
        var lastError: Error?
        while true {
            let sent: SidesPatch = pending
            do {
                let r = try await api.putSides(sent)
                changes += 1
                reply = r
                missing = false
                pending = pending.removing(sent)
                lastError = nil
                break
            } catch {
                lastError = error
                guard NudgeRetry.retry(after: error, attempt: attempt) else { break }
                try? await Task.sleep(nanoseconds: UInt64(NudgeRetry.waitsS[attempt] * 1_000_000_000))
                attempt += 1
                if pending.isEmpty { lastError = nil; break }
            }
        }
        inFlight = false
        if let e = lastError {
            // back to what the box has; Retry sends the same change again
            failedPatch = failedPatch.merged(with: pending)
            pending = SidesPatch()
            again = false
            failure = SendLine.reason(e)
        }
        if lastError == nil, !pending.isEmpty || again {
            again = false
            await flush()
        }
    }
}
