import XCTest

/// Which box address the app tries first follows the "This is home" geofence (APIClient.order).
final class AddressOrderTests: XCTestCase {
    let local = URL(string: "http://192.168.1.163:3000/api")!
    let remote = URL(string: "https://box.example.ts.net/api")!

    func testAwaySkipsTheHomeNetwork() {
        XCTAssertEqual(APIClient.order(local: local, remote: remote, atHome: false,
                                       lastGood: local.absoluteString), [remote])
    }

    func testAwayWithNoRemoteStillTriesHome() {
        XCTAssertEqual(APIClient.order(local: local, remote: nil, atHome: false, lastGood: nil), [local])
    }

    func testAtHomeTheHomeNetworkGoesFirst() {
        XCTAssertEqual(APIClient.order(local: local, remote: remote, atHome: true,
                                       lastGood: remote.absoluteString), [local, remote])
    }

    func testNotKnownTheLastGoodGoesFirst() {
        XCTAssertEqual(APIClient.order(local: local, remote: remote, atHome: nil,
                                       lastGood: remote.absoluteString), [remote, local])
        XCTAssertEqual(APIClient.order(local: local, remote: remote, atHome: nil, lastGood: nil),
                       [local, remote])
    }

    func testBlankAddressesAreLeftOut() {
        XCTAssertNil(APIClient.url("  / "))
        XCTAssertEqual(APIClient.url("https://box.example.ts.net/api/"), remote)
    }
}
