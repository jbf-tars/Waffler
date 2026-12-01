// waffler-calendar: the calendars already on this Mac, read with EventKit.
//
// Waffler's Python side (src/calendar_events.py) runs this helper and reads
// one JSON object from stdout:
//   waffler-calendar status            {"status": "..."}
//   waffler-calendar request           asks macOS for calendar access (the
//                                      system's own prompt), then {"status"}
//   waffler-calendar events FROM TO    {"status", "events": [...]} for events
//                                      between two times (seconds since 1970)
// status is one of: ready, not_asked, denied, write_only.
// "events" never asks for access: without it the list is empty.
//
// macOS asks on behalf of the app that started the helper (Waffler.app when
// packaged), so the app's Info.plist carries NSCalendarsFullAccessUsageDescription
// and the helper is signed with the app and shipped inside it. Nothing is
// written to any calendar, and nothing leaves the Mac.

import EventKit
import Foundation

setvbuf(stdout, nil, _IONBF, 0)

func emit(_ object: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: object, options: []),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    } else {
        print("{\"status\":\"error\"}")
    }
}

func statusWord() -> String {
    let s = EKEventStore.authorizationStatus(for: .event)
    if #available(macOS 14.0, *) {
        switch s {
        case .fullAccess: return "ready"
        case .writeOnly: return "write_only"
        case .notDetermined: return "not_asked"
        default: return "denied"
        }
    }
    switch s {
    case .authorized: return "ready"
    case .notDetermined: return "not_asked"
    default: return "denied"
    }
}

func request() {
    let store = EKEventStore()
    let done = DispatchSemaphore(value: 0)
    if #available(macOS 14.0, *) {
        store.requestFullAccessToEvents { _, _ in done.signal() }
    } else {
        store.requestAccess(to: .event) { _, _ in done.signal() }
    }
    // The person may take a while to answer the system's prompt.
    _ = done.wait(timeout: .now() + 300)
    emit(["status": statusWord()])
}

func email(_ url: URL?) -> String {
    guard let url = url, url.scheme?.lowercased() == "mailto" else { return "" }
    return url.absoluteString.dropFirst("mailto:".count).removingPercentEncoding ?? ""
}

func events(from: Double, to: Double) {
    let word = statusWord()
    guard word == "ready", to > from, to - from <= 7 * 24 * 3600 else {
        emit(["status": word, "events": []])
        return
    }
    let store = EKEventStore()
    let predicate = store.predicateForEvents(withStart: Date(timeIntervalSince1970: from),
                                             end: Date(timeIntervalSince1970: to), calendars: nil)
    var out: [[String: Any]] = []
    for e in store.events(matching: predicate).prefix(200) {
        if e.status == .canceled { continue }
        var people: [[String: Any]] = []
        for p in (e.attendees ?? []).prefix(100) {
            people.append(["name": p.name ?? "", "email": email(p.url), "me": p.isCurrentUser])
        }
        out.append([
            "id": e.eventIdentifier ?? "",
            "title": e.title ?? "",
            "start": e.startDate.timeIntervalSince1970,
            "end": e.endDate.timeIntervalSince1970,
            "all_day": e.isAllDay,
            "attendees": people,
        ])
    }
    emit(["status": word, "events": out])
}

let args = CommandLine.arguments
switch args.count > 1 ? args[1] : "" {
case "status":
    emit(["status": statusWord()])
case "request":
    request()
case "events" where args.count == 4:
    events(from: Double(args[2]) ?? 0, to: Double(args[3]) ?? 0)
default:
    FileHandle.standardError.write("usage: waffler-calendar status | request | events FROM TO\n".data(using: .utf8)!)
    exit(64)
}
