// Deck Storage Helper's own window, shown with Qt (which ships with SteamOS / KDE).
// Started by deck_storage_helper.py as:  qml6 window.qml -- http://127.0.0.1:<port>/?t=<key>
// It only ever loads the helper's own page on this device; other links are ignored.
import QtQuick
import QtQuick.Controls
import QtWebEngine

ApplicationWindow {
    id: win
    width: 1280
    height: 800
    minimumWidth: 640
    minimumHeight: 480
    visible: true
    title: "Deck Storage Helper"
    color: "#111214"

    readonly property string startUrl: {
        const args = Qt.application.arguments
        const last = args.length ? args[args.length - 1] : ""
        return /^http:\/\/127\.0\.0\.1:\d+\//.test(last) ? last : ""
    }

    Component.onCompleted: {
        Qt.application.name = "Deck Storage Helper"
        if (startUrl === "") Qt.exit(2)
    }

    WebEngineView {
        id: view
        anchors.fill: parent
        url: win.startUrl
        // Stay on the helper's page: refuse to navigate anywhere else or open new windows.
        onNavigationRequested: function(request) {
            if (!/^http:\/\/127\.0\.0\.1:\d+\//.test(request.url.toString()))
                request.reject()
        }
        onNewWindowRequested: function(request) { }
        onContextMenuRequested: function(request) { request.accepted = true }
    }
}
