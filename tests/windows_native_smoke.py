"""Exercise real Windows UIA and window capture on our own fixture only."""
import json
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from harness.desktop.service import DesktopService
from harness.desktop.discovery import propose
from harness.desktop.windows import DELIVERED
from harness.desktop.worker import DesktopWorker
from harness.desktop.overlay import control, Takeover
from test_desktop import MemoryLog


def main(pid):
    driver = DesktopWorker()
    window = None
    for _ in range(40):
        window = next((item for item in driver.windows()
                       if item.pid == pid and item.program == "polymedesktopfixture.exe"
                       and item.title == "Polyme desktop fixture"), None)
        if window:
            break
        time.sleep(0.25)
    assert window, "Could not find the test harness's own WinForms window"

    with tempfile.TemporaryDirectory() as temp:
        store = MemoryLog()
        service = DesktopService("smoke", store, driver, temp)
        proposal = propose(driver, "PolymeDesktopFixture", "Verify process identity")
        assert proposal["window"]["pid"] == pid
        service.grant(window, screenshots=True, vision=False, task=True)
        assert driver.process_target(window).process_identity == window.process_identity
        print("Application discovery and process scope: OK")
        snapshot = json.loads(service.observe(screenshot=True, full=True))
        frame, native, _ = driver.capture(window)
        with driver._physical_pixels():
            client_origin = driver.gui.ClientToScreen(window.hwnd, (0, 0))
        scale_x = frame.desktop_size[0] / frame.native_size[0]
        scale_y = frame.desktop_size[1] / frame.native_size[1]
        top, bottom = [
            (client_origin[0] + int(x * scale_x), client_origin[1] + int(y * scale_y))
            for x, y in ((10, 10), (10, 200))
        ]
        colors = [native.getpixel(frame.bitmap_point(x, y)) for x, y in (top, bottom)]
        assert colors[0][0] > colors[0][2] and colors[1][2] > colors[1][0], (
            colors, frame, top, bottom, sorted(native.getcolors(1 << 24), reverse=True)[:8],
        )
        assert driver._client_point(window.hwnd, bottom) == (10, 200)
        print("Native capture and client coordinates: OK")

        def ref(name, action, seen):
            return next(key for key, node in seen["nodes"].items()
                        if node["name"] == name and action in node["actions"])

        for label, action, extra in (("Fixture switch", "toggle", {}),
                                     ("Fixture range", "set_range", {"value": 55})):
            if action == "set_range":
                print("Slider:", [n for n in snapshot["nodes"].values() if n["role"] == "Slider"])
            element = ref(label, action, snapshot)
            result = json.loads(service.act(snapshot["snapshot_id"], action, element=element, **extra))
            assert result["status"] == "verified", result
            snapshot = json.loads(service.observe(full=True))
            print("Native", result["channel"], action, "and state feedback: OK")

        edit = ref("Fixture text", "set_value", snapshot)
        result = json.loads(service.act(snapshot["snapshot_id"], "set_value", element=edit, text="after"))
        assert result["status"] == "verified", result
        edit_input = result["input_observation"]
        current = json.loads(service.observe(full=True))
        button = ref("Save fixture", "click", current)
        result = json.loads(service.act(current["snapshot_id"], "click", element=button,
                                        expect_text="Saved after"))
        assert result["status"] == "verified", result
        print("Native UIA value, invoke and state verification: OK")
        print("Input observations:", {"set_value": edit_input, "invoke": result["input_observation"]})
        point = (client_origin[0] + int(245 * scale_x), client_origin[1] + int(80 * scale_y))
        assert driver.window_click(window, point) == DELIVERED
        for _ in range(20):
            if any(node.name == "Native saved" for node in driver.tree(window).nodes):
                print("Native background button message and read-back: OK")
                break
            time.sleep(0.1)
        else:
            raise AssertionError("Fixture did not acknowledge the targeted background message")


    # Exercise the notice and abort path only. Never send global input.
    try:
        with control(driver, window, [], lambda: True):
            raise AssertionError("Interrupted control was granted")
    except Takeover:
        print("Native notice and cancellation: OK")
    driver.close()


if __name__ == "__main__":
    main(int(sys.argv[1]))
