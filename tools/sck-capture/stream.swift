// Streaming spike: serve the Simulator window as H.264 over HTTP.
//
// Second step of the "own helper" option. The file spike proved the capture path
// (55.9 fps still, 17.9 fps while rotating, against serve-sim's 1.9-3.5). This one
// proves the *wire*: the same envelope serve-sim uses, so `daemon.relay_avcc` and
// the browser's WebCodecs path work without changes.
//
//   GET /stream.avcc   [len:u32 BE][tag:u8][payload] chunks
//                      first chunk: tag 0 + avcC description
//                      then:        tag 1 + one NAL unit
//   GET /health        {"status":"ok","frames":N,"fps":F,"width":W,"height":H}
//
//   sck-stream --port 3210 [--fps 30] [--bitrate 8] [--app Simulator]
//
// One client at a time is enough: the daemon relays to every browser.
//
// Build: tools/sck-capture/build.sh

import AppKit
import CoreMedia
import Network
import ScreenCaptureKit
import VideoToolbox

func argument(_ name: String, _ fallback: String) -> String {
    let args = CommandLine.arguments
    if let index = args.firstIndex(of: "--\(name)"), index + 1 < args.count {
        return args[index + 1]
    }
    return fallback
}

let port = UInt16(argument("port", "3210")) ?? 3210
let targetFPS = Double(argument("fps", "30")) ?? 30
let bitrateMbps = Double(argument("bitrate", "8")) ?? 8
let appName = argument("app", "Simulator")

// ── one client, and the statistics ─────────────────────────────────────────

final class Sink: @unchecked Sendable {
    private let lock = NSLock()
    private var connection: NWConnection?
    private var descriptionSent = false
    private(set) var frames = 0
    private(set) var width = 0
    private(set) var height = 0
    private var lastFrameAt = Date()

    func attach(_ new: NWConnection) {
        lock.lock()
        connection?.cancel()          // one viewer: a new one replaces the old
        connection = new
        descriptionSent = false
        lock.unlock()
        print("SCK_EVENT client attached")
    }

    func detach(_ old: NWConnection) {
        lock.lock()
        if connection === old { connection = nil }
        lock.unlock()
    }

    func noteSize(_ w: Int, _ h: Int) {
        lock.lock(); width = w; height = h; lock.unlock()
    }

    /// Send already-framed bytes, skipping everything if nobody is listening.
    func send(_ data: Data) {
        lock.lock()
        let target = connection
        lock.unlock()
        guard let target else { return }
        target.send(content: data, completion: .contentProcessed { error in
            if error != nil { self.detach(target) }
        })
    }

    /// The decoder needs the description exactly once per connection.
    func markDescriptionSent() {
        lock.lock(); descriptionSent = true; lock.unlock()
    }

    func needsDescription() -> Bool {
        lock.lock(); defer { lock.unlock() }
        return !descriptionSent && connection != nil
    }

    func countFrame() {
        lock.lock(); frames += 1; lastFrameAt = Date(); lock.unlock()
    }

    func stats() -> (frames: Int, width: Int, height: Int) {
        lock.lock(); defer { lock.unlock() }
        return (frames, width, height)
    }
}

let sink = Sink()

/// [len:u32 BE][tag:u8][payload]
func envelope(tag: UInt8, payload: Data) -> Data {
    var out = Data(capacity: payload.count + 5)
    var length = UInt32(payload.count + 1).bigEndian
    withUnsafeBytes(of: &length) { out.append(contentsOf: $0) }
    out.append(tag)
    out.append(payload)
    return out
}

// ── encoder ────────────────────────────────────────────────────────────────

final class Encoder: @unchecked Sendable {
    private let session: VTCompressionSession
    private var loggedDescription = false
    private(set) var submitted = 0
    private(set) var emitted = 0
    private var loggedStatus = false

    init?(width: Int, height: Int, fps: Double, bitsPerSecond: Int) {
        var session: VTCompressionSession?
        let status = VTCompressionSessionCreate(
            allocator: kCFAllocatorDefault,
            width: Int32(width), height: Int32(height),
            codecType: kCMVideoCodecType_H264,
            encoderSpecification: nil,
            imageBufferAttributes: nil,
            compressedDataAllocator: nil,
            outputCallback: { refcon, sourceFrameRefcon, status, _, sampleBuffer in
                guard status == noErr, let sourceFrameRefcon, let sampleBuffer else { return }
                let encoder = Unmanaged<Encoder>.fromOpaque(sourceFrameRefcon).takeUnretainedValue()
                encoder.handle(sampleBuffer)
            },
            refcon: nil,
            compressionSessionOut: &session)
        guard status == noErr, let session else {
            FileHandle.standardError.write("VTCompressionSessionCreate failed: \(status)\n".data(using: .utf8)!)
            return nil
        }
        self.session = session
        // Int does not bridge to CFNumber by itself; NSNumber does.
        _ = VTSessionSetProperty(session, key: kVTCompressionPropertyKey_RealTime, value: kCFBooleanTrue)
        _ = VTSessionSetProperty(session, key: kVTCompressionPropertyKey_AllowFrameReordering, value: kCFBooleanFalse)
        _ = VTSessionSetProperty(session, key: kVTCompressionPropertyKey_ProfileLevel,
                                 value: kVTProfileLevel_H264_Main_AutoLevel)
        _ = VTSessionSetProperty(session, key: kVTCompressionPropertyKey_AverageBitRate,
                                 value: NSNumber(value: bitsPerSecond))
        _ = VTSessionSetProperty(session, key: kVTCompressionPropertyKey_MaxKeyFrameInterval,
                                 value: NSNumber(value: Int(fps * 2)))
        _ = VTSessionSetProperty(session, key: kVTCompressionPropertyKey_ExpectedFrameRate,
                                 value: NSNumber(value: Int(fps)))
        VTCompressionSessionPrepareToEncodeFrames(session)
    }

    func encode(_ pixelBuffer: CVPixelBuffer, pts: CMTime) {
        var flags: VTEncodeInfoFlags = []
        let status = VTCompressionSessionEncodeFrame(
            session, imageBuffer: pixelBuffer, presentationTimeStamp: pts,
            duration: .invalid, frameProperties: nil,
            sourceFrameRefcon: Unmanaged.passUnretained(self).toOpaque(),
            infoFlagsOut: &flags)
        submitted += 1
        if status != noErr || flags.contains(.frameDropped) {
            if !loggedStatus {
                print("SCK_EVENT encode status=\(status) dropped=\(flags.contains(.frameDropped)) after \(submitted) frames")
                loggedStatus = true
            }
        }
    }

    /// avcC, exactly as the browser expects it before the first NAL.
    private func descriptionData(_ format: CMFormatDescription) -> Data? {
        var spsPointer: UnsafePointer<UInt8>?
        var spsSize = 0
        var count = 0
        guard CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
            format, parameterSetIndex: 0, parameterSetPointerOut: &spsPointer,
            parameterSetSizeOut: &spsSize, parameterSetCountOut: &count,
            nalUnitHeaderLengthOut: nil) == noErr, let spsPointer, spsSize >= 4 else { return nil }

        var ppsPointer: UnsafePointer<UInt8>?
        var ppsSize = 0
        guard CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
            format, parameterSetIndex: 1, parameterSetPointerOut: &ppsPointer,
            parameterSetSizeOut: &ppsSize, parameterSetCountOut: nil,
            nalUnitHeaderLengthOut: nil) == noErr, let ppsPointer, ppsSize > 0 else { return nil }

        var out = Data([0x01, spsPointer[1], spsPointer[2], spsPointer[3], 0xFF, 0xE1])
        var spsLength = UInt16(spsSize).bigEndian
        withUnsafeBytes(of: &spsLength) { out.append(contentsOf: $0) }
        out.append(Data(bytes: spsPointer, count: spsSize))
        out.append(0x01)
        var ppsLength = UInt16(ppsSize).bigEndian
        withUnsafeBytes(of: &ppsLength) { out.append(contentsOf: $0) }
        out.append(Data(bytes: ppsPointer, count: ppsSize))
        return out
    }

    func handle(_ sampleBuffer: CMSampleBuffer) {
        emitted += 1
        guard let format = CMSampleBufferGetFormatDescription(sampleBuffer) else { return }
        if !loggedDescription {
            print("SCK_EVENT first encoded sample")
            loggedDescription = true
        }
        if sink.needsDescription(), let avcc = descriptionData(format) {
            sink.send(envelope(tag: 0, payload: avcc))
            sink.markDescriptionSent()
        }
        guard let block = CMSampleBufferGetDataBuffer(sampleBuffer) else { return }
        var total = 0
        var pointer: UnsafeMutablePointer<Int8>?
        guard CMBlockBufferGetDataPointer(block, atOffset: 0, lengthAtOffsetOut: nil,
                                          totalLengthOut: &total, dataPointerOut: &pointer) == noErr,
              let pointer else { return }
        var offset = 0
        var out = Data()
        while offset + 4 <= total {
            var length: UInt32 = 0
            memcpy(&length, pointer + offset, 4)
            length = UInt32(bigEndian: length)
            offset += 4
            guard length > 0, offset + Int(length) <= total else { break }
            out.append(envelope(tag: 1, payload: Data(bytes: pointer + offset, count: Int(length))))
            offset += Int(length)
        }
        if !out.isEmpty {
            sink.send(out)
            sink.countFrame()
        }
    }
}

// ── capture ────────────────────────────────────────────────────────────────

final class Capture: NSObject, SCStreamOutput, @unchecked Sendable {
    private var encoder: Encoder?
    // The stream must outlive start(): with the completion-handler API start() returns
    // immediately, and a local SCStream is deallocated right after — capture then runs
    // with no output and no error (observed: 0 frames, "streaming" printed).
    private var stream: SCStream?
    private var framesSeen = 0
    private var outWidth = 0
    private var outHeight = 0

    var seen: Int { framesSeen }
    var submitted: Int { encoder?.submitted ?? 0 }
    var emitted: Int { encoder?.emitted ?? 0 }

    func start() async throws {
        // The window is not necessarily there the first time we look — a freshly
        // relaunched Simulator registers late, and one shot found 8 desktop windows
        // and no Simulator. Poll for up to 60 s instead of giving up.
        var window: SCWindow?
        var scanned = 0
        for attempt in 1...60 {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            scanned = content.windows.count
            let candidates = content.windows.filter {
                ($0.owningApplication?.applicationName ?? "").contains(appName)
                    && $0.frame.width > 200 && $0.frame.height > 200
            }
            if let best = candidates.max(by: {
                $0.frame.width * $0.frame.height < $1.frame.width * $1.frame.height
            }) {
                window = best
                print("SCK_EVENT window found on attempt \(attempt) among \(scanned)")
                break
            }
            if attempt % 10 == 0 {
                print("SCK_EVENT still no \(appName) window (saw \(scanned))")
            }
            try await Task.sleep(nanoseconds: 1_000_000_000)
        }
        guard let window else {
            FileHandle.standardError.write("no \(appName) window after 60 s (saw \(scanned))\n".data(using: .utf8)!)
            exit(3)
        }
        let width = Int(window.frame.width) * 2
        let height = Int(window.frame.height) * 2

        // NSScreen.main is not trustworthy here: in an accessory CLI app it reported
        // 1024x768 while a fitted 681-point-tall window was capturing fine. So do not
        // scale to it — just refuse absurd sizes and say what we are capturing.
        // (A window at Physical Size does break capture, but that is fixed by leaving
        // Simulator fitted, not by shrinking the request.)
        let saneLimit = 4096
        var outW = width, outH = height
        if width > saneLimit || height > saneLimit {
            let scale = min(Double(saneLimit) / Double(width), Double(saneLimit) / Double(height))
            outW = Int(Double(width) * scale)
            outH = Int(Double(height) * scale)
            print("SCK_EVENT window \(width)x\(height) is implausible; capturing \(outW)x\(outH)")
        }
        sink.noteSize(outW, outH)

        let config = SCStreamConfiguration()
        config.width = outW
        config.height = outH
        config.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(targetFPS))
        config.pixelFormat = kCVPixelFormatType_32BGRA
        config.showsCursor = false
        config.queueDepth = 8
        self.outWidth = outW
        self.outHeight = outH

        let filter = SCContentFilter(desktopIndependentWindow: window)
        let stream = SCStream(filter: filter, configuration: config, delegate: nil)
        try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: .global(qos: .userInteractive))
        self.stream = stream          // keep it alive: see the property comment
        print("SCK_EVENT starting capture")
        // Completion handler, not `await`: the async form hung with no timeout and no
        // error, leaving the helper serving /health while capturing nothing. This way
        // a failure is a message we can see.
        stream.startCapture { error in
            if let error {
                print("SCK_EVENT startCapture error: \(error)")
            } else {
                print("SCK_EVENT streaming window \(Int(window.frame.width))x\(Int(window.frame.height)) -> \(outW)x\(outH) @ \(Int(targetFPS))fps")
            }
        }
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer,
                of type: SCStreamOutputType) {
        guard type == .screen, sampleBuffer.isValid,
              let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        if framesSeen == 0 { print("SCK_EVENT first capture frame") }
        framesSeen += 1
        // Lazy: the encoder is created on the first frame. Building it before
        // startCapture() was one of the two places the helper could hang, and a
        // capture should never depend on the encoder being ready.
        if encoder == nil {
            print("SCK_EVENT creating encoder \(outWidth)x\(outHeight)")
            encoder = Encoder(width: outWidth, height: outHeight, fps: targetFPS,
                              bitsPerSecond: Int(bitrateMbps * 1_000_000))
            print("SCK_EVENT encoder \(encoder == nil ? "failed" : "ready")")
        }
        encoder?.encode(pixelBuffer, pts: CMSampleBufferGetPresentationTimeStamp(sampleBuffer))
    }
}

// ── HTTP ───────────────────────────────────────────────────────────────────

final class Server: @unchecked Sendable {
    private let listener: NWListener

    init(port: UInt16) throws {
        let parameters = NWParameters.tcp
        parameters.allowLocalEndpointReuse = true
        parameters.requiredInterfaceType = .loopback
        listener = try NWListener(using: parameters, on: NWEndpoint.Port(rawValue: port)!)
    }

    func run() {
        listener.newConnectionHandler = { connection in
            connection.start(queue: .global())
            connection.receive(minimumIncompleteLength: 1, maximumLength: 8192) { data, _, _, _ in
                guard let data, let text = String(data: data, encoding: .utf8),
                      let requestLine = text.split(separator: "\r\n").first else {
                    connection.cancel(); return
                }
                let parts = requestLine.split(separator: " ")
                let path = parts.count > 1 ? String(parts[1]) : "/"
                switch path {
                case "/health":
                    let stats = sink.stats()
                    let body = "{\"status\":\"ok\",\"frames\":\(stats.frames),\"width\":\(stats.width),\"height\":\(stats.height)}"
                    connection.send(content: Data("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: \(body.utf8.count)\r\nConnection: close\r\n\r\n\(body)".utf8),
                                    completion: .contentProcessed { _ in connection.cancel() })
                case "/stream.avcc":
                    let head = "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n"
                    connection.send(content: Data(head.utf8), completion: .contentProcessed { _ in
                        sink.attach(connection)
                        connection.stateUpdateHandler = { state in
                            if case .failed = state { sink.detach(connection) }
                            if case .cancelled = state { sink.detach(connection) }
                        }
                    })
                default:
                    connection.send(content: Data("HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n".utf8),
                                    completion: .contentProcessed { _ in connection.cancel() })
                }
            }
        }
        listener.start(queue: .global())
    }
}

// ── main ───────────────────────────────────────────────────────────────────

@main
struct StreamMain {
    static func main() async {
        // Unbuffered: `print` to a redirected file is block-buffered, so a killed
        // process leaves an empty log — which is exactly what happened the first time.
        setvbuf(stdout, nil, _IONBF, 0)
        print("SCK_EVENT starting (port \(port), fps \(Int(targetFPS)), \(bitrateMbps) Mbps)")

        // A CLI tool has no window-server connection and ScreenCaptureKit asserts
        // on that. An accessory NSApplication gives it one, no dock icon.
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        _ = CGMainDisplayID()

        do {
            let server = try Server(port: port)
            server.run()
            print("SCK_EVENT listening on 127.0.0.1:\(port)")
        } catch {
            FileHandle.standardError.write("listener failed: \(error)\n".data(using: .utf8)!)
            exit(5)
        }

        let capture = Capture()

        // Periodic stats, so a log shows whether frames are flowing at all. A
        // DispatchSourceTimer, not a RunLoop Timer: there is no run loop here.
        let statsTimer = DispatchSource.makeTimerSource(queue: .global(qos: .utility))
        statsTimer.schedule(deadline: .now() + 5, repeating: 5)
        statsTimer.setEventHandler {
            let stats = sink.stats()
            print("SCK_LIVE frames=\(stats.frames) captured=\(capture.seen) "
                  + "submitted=\(capture.submitted) emitted=\(capture.emitted) "
                  + "size=\(stats.width)x\(stats.height)")
        }
        statsTimer.resume()

        // Await the capture on THIS task. An earlier version wrapped it in
        // `Task { }` and ended main() with dispatchMain(): the task inherited the
        // main actor, dispatchMain() owned it, and startCapture() never ran — the
        // server answered /health while the capture produced zero frames.
        do {
            try await capture.start()
        } catch {
            FileHandle.standardError.write("capture failed: \(error)\n".data(using: .utf8)!)
            exit(4)
        }

        // Stay alive without owning the main actor.
        while true {
            try? await Task.sleep(nanoseconds: 3_600 * 1_000_000_000)
        }
    }
}
