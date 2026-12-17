import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking   // Linux only (the API contract check)
#endif

/// Talks straight to Eight Sleep's cloud, for the nights the bed's computer is off. Same calls the
/// Eight Sleep app makes (and the box uses). Foundation only: the sign-in is typed on the phone
/// at runtime and kept in the Keychain by the app target, never in the repo.
public struct EightSession: Codable, Equatable {
    public var accessToken: String
    public var refreshToken: String
    public var userId: String
    public var expiresAt: Date
    public init(accessToken: String, refreshToken: String, userId: String, expiresAt: Date) {
        self.accessToken = accessToken
        self.refreshToken = refreshToken
        self.userId = userId
        self.expiresAt = expiresAt
    }
}

public enum EightError: LocalizedError {
    case badLogin
    case signedOut
    case network(String)
    case http(Int)

    public var errorDescription: String? {
        switch self {
        case .badLogin: return "Eight Sleep didn't accept that email and password."
        case .signedOut: return "Sign in to Eight Sleep in Settings first."
        case .network(let why): return "Can't reach Eight Sleep (\(why))."
        case .http(let code): return "Eight Sleep said \(code)."
        }
    }
}

public struct EightBedState: Equatable {
    public var level: Int
    public var isOn: Bool
}

public final class EightDirect {
    // The Eight Sleep app's public client id/secret, the same ones the box uses
    // (sleepctl/adapters/eightsleep_direct.py).
    static let clientId = "0894c7f33bb94800a03f1f4df13a4f38"
    static let clientSecret = "f0954a3ed5763ba3d06834c73731a32f15f168f47d4f164751275def86db0c76"
    static let authURL = URL(string: "https://auth-api.8slp.net/v1/tokens")!
    static let appAPI = "https://app-api.8slp.net/v1"

    private let session: URLSession

    public init(session: URLSession = .shared) { self.session = session }

    // MARK: sign-in

    public func login(email: String, password: String) async throws -> EightSession {
        try await token(body: ["grant_type": "password", "username": email, "password": password],
                        priorUser: "", priorRefresh: "")
    }

    public func refresh(_ s: EightSession) async throws -> EightSession {
        try await token(body: ["grant_type": "refresh_token", "refresh_token": s.refreshToken],
                        priorUser: s.userId, priorRefresh: s.refreshToken)
    }

    private func token(body: [String: String], priorUser: String, priorRefresh: String) async throws -> EightSession {
        var b = body
        b["client_id"] = Self.clientId
        b["client_secret"] = Self.clientSecret
        var req = URLRequest(url: Self.authURL, timeoutInterval: 15)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        req.httpBody = try JSONSerialization.data(withJSONObject: JSONSafe.clean(b))
        let (data, code) = try await send(req)
        guard code == 200,
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let access = obj["access_token"] as? String
        else { throw code == 400 || code == 401 || code == 403 ? EightError.badLogin : EightError.http(code) }
        let expires = (obj["expires_in"] as? Double) ?? 72000
        return EightSession(
            accessToken: access,
            refreshToken: (obj["refresh_token"] as? String) ?? priorRefresh,
            userId: (obj["userId"] as? String) ?? priorUser,
            expiresAt: Date().addingTimeInterval(expires))
    }

    // MARK: the bed

    public func state(_ s: EightSession) async throws -> EightBedState {
        let obj = try await call("GET", s, body: nil)
        let level = (obj["currentLevel"] as? Int) ?? Int((obj["currentLevel"] as? Double) ?? 0)
        let type = ((obj["currentState"] as? [String: Any])?["type"] as? String) ?? "smart"
        return EightBedState(level: level, isOn: type != "off")
    }

    /// Turn the side on, then set the level (-100 ... 100), as the Eight Sleep app does.
    public func setLevel(_ s: EightSession, level: Int) async throws {
        _ = try await call("PUT", s, body: ["currentState": ["type": "smart"]])
        _ = try await call("PUT", s, body: ["currentLevel": max(-100, min(100, level))])
    }

    public func turnOff(_ s: EightSession) async throws {
        _ = try await call("PUT", s, body: ["currentState": ["type": "off"]])
    }

    private func call(_ method: String, _ s: EightSession, body: [String: Any]?) async throws -> [String: Any] {
        guard !s.userId.isEmpty, let url = URL(string: "\(Self.appAPI)/users/\(s.userId)/temperature")
        else { throw EightError.signedOut }
        var req = URLRequest(url: url, timeoutInterval: 15)
        req.httpMethod = method
        req.setValue("Bearer \(s.accessToken)", forHTTPHeaderField: "Authorization")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        if let body { req.httpBody = try JSONSerialization.data(withJSONObject: JSONSafe.clean(body)) }
        let (data, code) = try await send(req)
        if code == 401 { throw EightError.signedOut }
        guard (200..<300).contains(code) else { throw EightError.http(code) }
        return (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
    }

    private func send(_ req: URLRequest) async throws -> (Data, Int) {
        do {
            let (data, resp) = try await session.data(for: req)
            return (data, (resp as? HTTPURLResponse)?.statusCode ?? 0)
        } catch {
            throw EightError.network((error as? URLError)?.localizedDescription ?? error.localizedDescription)
        }
    }
}
