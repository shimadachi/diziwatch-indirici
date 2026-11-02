// The player's picture, drawn by the graphics card (see VideoSurface in playerview.py).
import QtQuick
import QtMultimedia

Rectangle {
    color: "black"
    property bool dimmed: false
    property alias videoSink: video.videoSink

    VideoOutput {
        id: video
        anchors.fill: parent
    }

    // Behind "Bölüm bitti" and errors.
    Rectangle {
        x: video.contentRect.x
        y: video.contentRect.y
        width: video.contentRect.width
        height: video.contentRect.height
        color: "#96000000"
        visible: parent.dimmed
    }
}
