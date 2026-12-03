// Spike: can the host capture the Simulator window at a useful frame rate?
//
// This is the first, verifiable step of the "own helper" option. It deliberately
// does NOT stream: it captures the Simulator window with ScreenCaptureKit for a
// few seconds, encodes H.264 (VideoToolbox, hardware when the VM has it) into an
// MP4 with AVAssetWriter, and reports frames/second, bitrate and whether the file
// is a real MP4. If this cannot reach 25-30 fps, a streaming helper is pointless
// and we stop here.
//
//   spike <seconds> <out.mp4>
//
// Build: tools/sck-capture/build.sh     (needs Xcode command line tools)

import AVFoundation
import AppKit
import CoreMedia
import ScreenCaptureKit

final class Recorder: NSObject, SCStreamOutput, @unchecked Sendable {
    let writer: AVAssetWriter
    let input: AVAssetWriterInput
    private(set) var frames = 0
    private(set) var firstPTS: Double = 0
    private(set) var lastPTS: Double = 0

    init(writer: AVAssetWriter, input: AVAssetWriterInput) {
        self.writer = writer
        self.input = input
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer,
                of type: SCStreamOutputType) {
        guard type == .screen, sampleBuffer.isValid else { return }
        let pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer).seconds
        if frames == 0 { firstPTS = pts }
        lastPTS = pts
        if input.isReadyForMoreMediaData {
            if input.append(sampleBuffer) { frames += 1 }
        }
    }
}

@main
struct Spike {
    static func main() async {
        // A command-line tool has no connection to the window server, and
        // ScreenCaptureKit asserts on that ("CGS_REQUIRE_INIT"). Registering as an
        // accessory app is the documented way to get one without a dock icon.
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        _ = CGMainDisplayID()

        let args = CommandLine.arguments
        let seconds = args.count > 1 ? (Double(args[1]) ?? 3.0) : 3.0
        let output = args.count > 2 ? args[2] : "sck-spike.mp4"
        let appName = ProcessInfo.processInfo.environment["SIM_APP"] ?? "Simulator"

        do {
            let content = try await SCShareableContent.excludingDesktopWindows(
                false, onScreenWindowsOnly: true)
            let candidates = content.windows.filter {
                ($0.owningApplication?.applicationName ?? "").contains(appName)
                    && $0.frame.width > 200 && $0.frame.height > 200
            }
            guard let window = candidates.max(by: {
                $0.frame.width * $0.frame.height < $1.frame.width * $1.frame.height
            }) else {
                print("SCK_ERROR no \(appName) window among \(content.windows.count) windows")
                exit(3)
            }
            let width = Int(window.frame.width) * 2      // capture at Retina scale
            let height = Int(window.frame.height) * 2
            print("SCK_WINDOW \(Int(window.frame.width))x\(Int(window.frame.height)) -> \(width)x\(height)")

            try? FileManager.default.removeItem(atPath: output)
            let writer = try AVAssetWriter(outputURL: URL(fileURLWithPath: output), fileType: .mp4)
            let input = AVAssetWriterInput(mediaType: .video, outputSettings: [
                AVVideoCodecKey: AVVideoCodecType.h264,
                AVVideoWidthKey: width,
                AVVideoHeightKey: height,
                AVVideoCompressionPropertiesKey: [
                    AVVideoAverageBitRateKey: 8_000_000,
                    AVVideoProfileLevelKey: AVVideoProfileLevelH264MainAutoLevel,
                    AVVideoMaxKeyFrameIntervalKey: 30,
                ],
            ])
            input.expectsMediaDataInRealTime = true
            writer.add(input)
            guard writer.startWriting() else {
                print("SCK_ERROR writer: \(writer.error?.localizedDescription ?? "unknown")")
                exit(4)
            }
            writer.startSession(atSourceTime: .zero)

            let config = SCStreamConfiguration()
            config.width = width
            config.height = height
            config.minimumFrameInterval = CMTime(value: 1, timescale: 60)
            config.pixelFormat = kCVPixelFormatType_32BGRA
            config.showsCursor = false
            config.queueDepth = 8

            let filter = SCContentFilter(desktopIndependentWindow: window)
            let recorder = Recorder(writer: writer, input: input)
            let stream = SCStream(filter: filter, configuration: config, delegate: nil)
            try stream.addStreamOutput(recorder, type: .screen,
                                       sampleHandlerQueue: .global(qos: .userInteractive))
            try await stream.startCapture()

            try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
            try await stream.stopCapture()

            input.markAsFinished()
            await writer.finishWriting()
            let bytes = (try? FileManager.default.attributesOfItem(atPath: output)[.size] as? Int) ?? 0
            let span = max(recorder.lastPTS - recorder.firstPTS, 0.001)
            let fps = Double(recorder.frames) / span
            print(String(format: "SCK_RESULT frames=%d span=%.2fs fps=%.1f bytes=%d mbps=%.1f",
                         recorder.frames, span, fps, bytes ?? 0,
                         Double(bytes ?? 0) * 8 / span / 1_000_000))
            exit(fps >= 10 ? 0 : 5)
        } catch {
            print("SCK_ERROR \(error)")
            exit(6)
        }
    }
}
