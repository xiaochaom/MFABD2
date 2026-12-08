"""Use MaaFramework's Gamescope capture and input with a 16:9 game viewport."""

import os
import re
import subprocess
from dataclasses import dataclass

import numpy as np
from maa.controller import CustomController, LinuxController
from maa.define import MaaLinuxInputMethodEnum, MaaLinuxScreencapMethodEnum
from maa.toolkit import Toolkit


@dataclass(frozen=True)
class Viewport:
    x: int
    y: int
    width: int
    height: int

    @classmethod
    def from_frame(cls, image):
        height, width = image.shape[:2]
        game_height = round(width * 9 / 16)
        top = (height - game_height) // 2
        if abs(width * 9 - height * 16) <= 8:
            return cls(0, 0, width, height)
        if (top > 0 and height - game_height <= height // 5
                and image[:top].max() <= 12 and image[top + game_height:].max() <= 12):
            return cls(0, top, width, game_height)
        raise RuntimeError(f"游戏截图是 {width}×{height}，未找到 16:9 游戏画面")

    def point(self, x, y):
        return self.x + max(0, min(x, self.width - 1)), self.y + max(0, min(y, self.height - 1))


def xprop(display, *args):
    return subprocess.check_output(
        ["xprop", *args], env={**os.environ, "DISPLAY": display}, text=True, timeout=2,
        stderr=subprocess.DEVNULL,
    )


def foreground(display):
    props = xprop(display, "-root", "GAMESCOPE_FOCUSED_APP", "GAMESCOPE_FOCUSED_APP_GFX",
                  "GAMESCOPE_FOCUSED_WINDOW", "GAMESCOPE_FOCUS_DISPLAY",
                  "GAMESCOPE_MOUSE_FOCUS_DISPLAY", "GAMESCOPE_KEYBOARD_FOCUS_DISPLAY")
    values = dict(re.findall(r"(GAMESCOPE_\w+)\([^)]*\) = (.+)", props))
    app = int(values["GAMESCOPE_FOCUSED_APP"])
    if app in (0, 769) or app != int(values["GAMESCOPE_FOCUSED_APP_GFX"]):
        raise RuntimeError("请把 BrownDust II 切到 Gamescope 前台")
    window = int(values["GAMESCOPE_FOCUSED_WINDOW"])
    packed_display = values["GAMESCOPE_FOCUS_DISPLAY"]
    if any(values[key] != packed_display for key in (
            "GAMESCOPE_MOUSE_FOCUS_DISPLAY", "GAMESCOPE_KEYBOARD_FOCUS_DISPLAY")):
        raise RuntimeError("Steam 或其他窗口占用了游戏的键鼠焦点")
    if packed_display.startswith('"'):
        game_display = packed_display.strip('"')
    else:
        game_display = int(packed_display.split(",")[0]).to_bytes(4, "little").split(b"\0")[0].decode()
    if not re.fullmatch(r":[0-9]+(?:\.0)?", game_display):
        raise RuntimeError("无法读取 Gamescope 游戏显示")
    return app, window, game_display


class GamescopeController(CustomController):
    def __init__(self):
        self._handle = None
        instances = [item for item in Toolkit.find_gamescope_instances()
                     if item.pipewire_node_id and item.eis_socket_path]
        if len(instances) != 1:
            raise RuntimeError("需要唯一一个带 PipeWire 和 EIS 的 Gamescope 会话")
        instance = instances[0]
        self.display = f":{instance.display_no}"
        self.identity = foreground(self.display)
        _, window, game_display = self.identity
        title = xprop(game_display, "-id", hex(window), "WM_NAME", "_NET_WM_NAME", "WM_CLASS")
        if not re.search(r"Brown[\s_-]*Dust[\s_:-]*(?:II|2)\b", title, re.I):
            raise RuntimeError("当前前台窗口不是 BrownDust II")
        self.native = LinuxController({
            "screencap_method": MaaLinuxScreencapMethodEnum.PipeWire,
            "input_method": MaaLinuxInputMethodEnum.Libei,
            "pw_node_id": instance.pipewire_node_id,
            "eis_socket_path": instance.eis_socket_path,
            "use_win32_vk_code": True,
        })
        self.native.set_screenshot_use_raw_size(True)
        self.viewport = None
        self.input_viewport = None
        self.error = None
        self.buttons = set()
        self.keys = set()
        super().__init__()

    def connect(self):
        return self.native.post_connection().wait().succeeded

    def request_uuid(self):
        return f"gamescope-bd2-{self.identity[0]}"

    def check_focus(self):
        if self.error:
            raise RuntimeError(self.error)
        try:
            if foreground(self.display) != self.identity:
                raise RuntimeError("游戏窗口已切换")
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
            self.error = f"BrownDust II 已失去前台焦点：{exc}"
            raise RuntimeError(self.error) from exc

    def screencap(self):
        try:
            self.check_focus()
            image = self.native.post_screencap().wait().get()
            if image is None or not image.size:
                raise RuntimeError("Gamescope 未返回画面")
            self.check_focus()
            viewport = Viewport.from_frame(image)
            if viewport != self.viewport:
                _, window, game_display = self.identity
                info = subprocess.check_output(
                    ["xwininfo", "-id", hex(window)], env={**os.environ, "DISPLAY": game_display},
                    text=True, timeout=2, stderr=subprocess.DEVNULL,
                )
                match = re.search(r"Width:\s*(\d+).*?Height:\s*(\d+)", info, re.S)
                window_size = tuple(map(int, match.groups())) if match else None
                if window_size == (viewport.width, viewport.height):
                    # EIS on the game Xwayland display uses window coordinates. The compositor's
                    # letterboxing is outside this window and exists only in the captured frame.
                    self.input_viewport = Viewport(0, 0, viewport.width, viewport.height)
                elif window_size == (image.shape[1], image.shape[0]):
                    self.input_viewport = viewport
                else:
                    raise RuntimeError(f"无法映射 Gamescope 截图到游戏窗口：{window_size}")
                print(f"Gamescope {image.shape[1]}×{image.shape[0]} → {viewport}，输入 {self.input_viewport}",
                      flush=True)
                self.viewport = viewport
            return image[viewport.y:viewport.y + viewport.height,
                         viewport.x:viewport.x + viewport.width].copy()
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            self.error = str(exc)
            return np.empty((0, 0, 3), dtype=np.uint8)

    def input(self, method, *args):
        try:
            self.check_focus()
            return method(*args).wait().succeeded
        except RuntimeError:
            return False

    def touch_down(self, contact, x, y, pressure):
        if self.input_viewport and self.input(self.native.post_touch_down,
                                             *self.input_viewport.point(x, y), contact, pressure):
            self.buttons.add(contact)
            return True
        return False

    def touch_move(self, contact, x, y, pressure):
        return bool(self.input_viewport and self.input(self.native.post_touch_move,
                                                      *self.input_viewport.point(x, y), contact, pressure))

    def touch_up(self, contact):
        if contact not in self.buttons:
            return False
        self.buttons.remove(contact)
        return self.native.post_touch_up(contact).wait().succeeded

    def key_down(self, keycode):
        if self.input(self.native.post_key_down, keycode):
            self.keys.add(keycode)
            return True
        return False

    def key_up(self, keycode):
        if keycode not in self.keys:
            return False
        self.keys.remove(keycode)
        return self.native.post_key_up(keycode).wait().succeeded

    def input_text(self, text):
        return self.input(self.native.post_input_text, text)

    def scroll(self, dx, dy):
        return self.input(self.native.post_scroll, dx, dy)

    def relative_move(self, dx, dy):
        return self.input(self.native.post_relative_move, dx, dy)

    def inactive(self):
        for contact in list(self.buttons):
            self.touch_up(contact)
        for keycode in list(self.keys):
            self.key_up(keycode)
        return True

    def unsupported(self, *_):
        return False

    # CustomController advertises touch and key down/up; the framework composes clicks and swipes.
    click = swipe = click_key = start_app = stop_app = unsupported
