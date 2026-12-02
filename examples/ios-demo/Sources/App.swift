// MobileLab demo app — a deliberately small, deterministic UI to exercise
// install → launch → interact → verify from a remote client.
//
// Built without Xcode project machinery: swiftc + a hand-written .app bundle
// (see scripts/build-ios-app.sh). Programmatic UIKit, legacy app lifecycle, so
// no storyboards or scene manifests are involved.

import UIKit

@main
final class AppDelegate: UIResponder, UIApplicationDelegate {
    var window: UIWindow?
    static weak var rootController: ViewController?

    func application(_ application: UIApplication,
                     didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]?) -> Bool {
        let window = UIWindow(frame: UIScreen.main.bounds)
        let controller = ViewController()
        let nav = UINavigationController(rootViewController: controller)
        window.rootViewController = nav
        window.makeKeyAndVisible()
        self.window = window
        AppDelegate.rootController = controller
        return true
    }

    func application(_ app: UIApplication, open url: URL,
                     options: [UIApplication.OpenURLOptionsKey: Any] = [:]) -> Bool {
        AppDelegate.rootController?.handleDeepLink(url)
        return true
    }
}

final class ViewController: UIViewController, UITextFieldDelegate {
    private let titleLabel = UILabel()
    private let countLabel = UILabel()
    private let echoLabel = UILabel()
    private let field = UITextField()
    private let incrementButton = UIButton(type: .system)
    private let nextButton = UIButton(type: .system)
    private var count = 0

    override func loadView() {
        let root = UIView()
        root.backgroundColor = .systemBackground
        root.accessibilityIdentifier = "root"

        titleLabel.text = "MobileLab Demo"
        titleLabel.font = .boldSystemFont(ofSize: 26)
        titleLabel.accessibilityIdentifier = "title"

        countLabel.text = "Count: 0"
        countLabel.font = .monospacedDigitSystemFont(ofSize: 22, weight: .medium)
        countLabel.accessibilityIdentifier = "count"
        countLabel.isAccessibilityElement = true
        countLabel.accessibilityLabel = "Count: 0"

        incrementButton.setTitle("Increment", for: .normal)
        incrementButton.accessibilityIdentifier = "increment"
        incrementButton.addTarget(self, action: #selector(increment), for: .touchUpInside)
        incrementButton.titleLabel?.font = .systemFont(ofSize: 20)

        field.placeholder = "Type here"
        field.borderStyle = .roundedRect
        field.accessibilityIdentifier = "input"
        field.accessibilityLabel = "Type here"
        field.delegate = self
        field.addTarget(self, action: #selector(editingChanged), for: .editingChanged)

        echoLabel.text = "Echo: "
        echoLabel.accessibilityIdentifier = "echo"
        echoLabel.isAccessibilityElement = true
        echoLabel.accessibilityLabel = "Echo: "

        nextButton.setTitle("Next screen", for: .normal)
        nextButton.accessibilityIdentifier = "next"
        nextButton.addTarget(self, action: #selector(nextScreen), for: .touchUpInside)
        nextButton.titleLabel?.font = .systemFont(ofSize: 20)

        let stack = UIStackView(arrangedSubviews: [
            titleLabel, countLabel, incrementButton, field, echoLabel, nextButton,
        ])
        stack.axis = .vertical
        stack.spacing = 22
        stack.alignment = .fill
        stack.translatesAutoresizingMaskIntoConstraints = false
        root.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: root.safeAreaLayoutGuide.leadingAnchor, constant: 24),
            stack.trailingAnchor.constraint(equalTo: root.safeAreaLayoutGuide.trailingAnchor, constant: -24),
            stack.topAnchor.constraint(equalTo: root.safeAreaLayoutGuide.topAnchor, constant: 48),
        ])
        view = root
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        navigationItem.title = "Demo"
    }

    @objc private func increment() {
        count += 1
        let text = "Count: \(count)"
        countLabel.text = text
        countLabel.accessibilityLabel = text
        UIAccessibility.post(notification: .layoutChanged, argument: countLabel)
    }

    @objc private func editingChanged() {
        let text = "Echo: \(field.text ?? "")"
        echoLabel.text = text
        echoLabel.accessibilityLabel = text
    }

    @objc private func nextScreen() {
        let second = SecondViewController()
        navigationController?.pushViewController(second, animated: true)
    }

    func handleDeepLink(_ url: URL) {
        let text = "Deep link: \(url.absoluteString)"
        echoLabel.text = text
        echoLabel.accessibilityLabel = text
        countLabel.text = "Count: \(count)"
    }
}

final class SecondViewController: UIViewController {
    override func loadView() {
        let root = UIView()
        root.backgroundColor = .secondarySystemBackground
        let label = UILabel()
        label.text = "Second screen"
        label.font = .systemFont(ofSize: 24, weight: .semibold)
        label.accessibilityIdentifier = "screen2"
        label.isAccessibilityElement = true
        label.translatesAutoresizingMaskIntoConstraints = false
        root.addSubview(label)
        NSLayoutConstraint.activate([
            label.centerXAnchor.constraint(equalTo: root.centerXAnchor),
            label.centerYAnchor.constraint(equalTo: root.centerYAnchor),
        ])
        view = root
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        navigationItem.title = "Second"
    }
}
