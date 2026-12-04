from __future__ import annotations

import codecs
import threading
import serial
from serial.tools import list_ports
from core import field


class SerialMonitor:
    id = "serial"
    name = "串口监控"
    description = "多串口独立收发、后台监控和共享通信记录。"
    actions = {
        "ports": dict(label="扫描串口", fields=[]),
        "status": dict(label="连接状态", fields=[field("port", "串口（留空为默认）", "", remember=False)]),
        "connect": dict(label="连接", fields=[
            field("port", "串口", "COM14"), field("baudrate", "波特率", 1500000, kind="int"),
            field("bytesize", "数据位", 8, [5, 6, 7, 8], "int"),
            field("parity", "校验位", "N", ["N", "E", "O", "M", "S"]),
            field("stopbits", "停止位", 1, [1, 1.5, 2], "float"),
            field("encoding", "编码", "utf-8", ["utf-8", "gb18030", "ascii"]),
            field("dtr", "DTR", False, kind="bool"), field("rts", "RTS", False, kind="bool")]),
        "disconnect": dict(label="断开并释放串口", fields=[field("port", "串口（留空为默认）", "", remember=False)]),
        "send": dict(label="发送", destructive=True, fields=[field("text", "发送内容"),
            field("hex_mode", "十六进制", False, kind="bool"),
            field("newline", "结尾", "CRLF", ["CRLF", "LF", "CR", "NONE"]),
            field("port", "串口（留空为默认）", "", remember=False)])}

    for _action, _definition in actions.items():
        _definition["read_only"] = _action in ("ports", "status")
        _definition.setdefault("destructive", False)
    actions["connect"]["destructive"] = True
    actions["disconnect"]["destructive"] = True
    del _action, _definition

    def __init__(self, activity, resources):
        self.activity, self.resources = activity, resources
        self.lock = threading.RLock()
        self.connections = {}
        self.default_port = None
        self.last_configuration = {}

    def ports(self):
        return [dict(port=p.device, description=p.description, hwid=p.hwid) for p in list_ports.comports()]

    def _snapshot(self, state):
        if state is None:
            return dict(connected=False, port=None, baudrate=None, rx_bytes=0, tx_bytes=0,
                        error="", configuration=dict(self.last_configuration))
        return dict(connected=state["device"].is_open, port=state["port"], baudrate=state["baudrate"],
                    rx_bytes=state["rx"], tx_bytes=state["tx"], error=state["error"],
                    configuration=dict(state["configuration"]))

    def status(self, port=""):
        with self.lock:
            key = port.upper() if port else self.default_port
            result = self._snapshot(self.connections.get(key))
            result["connections"] = {state["port"]: self._snapshot(state) for state in self.connections.values()}
            result["default_port"] = self.connections[self.default_port]["port"] if self.default_port in self.connections else None
            return result

    def connect(self, port="COM14", baudrate=1500000, bytesize=8, parity="N", stopbits=1,
                encoding="utf-8", dtr=False, rts=False):
        if not port:
            raise ValueError("串口不能为空")
        with self.lock:
            key = port.upper()
            if key in self.connections:
                raise ValueError(f"串口 {port} 已连接")
            codecs.lookup(encoding)
            self.resources.acquire(port, self.id)
            device = None
            try:
                device = serial.serial_for_url(port, do_not_open=True, baudrate=int(baudrate),
                    bytesize=int(bytesize), parity=parity, stopbits=float(stopbits), timeout=0.1, write_timeout=2)
                device.dtr, device.rts = bool(dtr), bool(rts)
                device.open()
                configuration = dict(port=port, baudrate=int(baudrate), bytesize=int(bytesize), parity=parity,
                                     stopbits=float(stopbits), encoding=encoding, dtr=bool(dtr), rts=bool(rts))
                state = dict(port=port, baudrate=int(baudrate), device=device, encoding=encoding,
                             configuration=configuration, rx=0, tx=0, error="", worker=None)
                self.connections[key] = state
                self.last_configuration = configuration
                if self.default_port is None and len(self.connections) == 1:
                    self.default_port = key
                state["worker"] = threading.Thread(target=self._receive, args=(key, state), daemon=True)
                state["worker"].start()
                return self.status(port)
            except Exception:
                self.connections.pop(key, None)
                if self.default_port == key:
                    self.default_port = None
                if device:
                    device.close()
                self.resources.release(port, self.id)
                raise

    def _receive(self, key, state):
        device = state["device"]
        decoder = codecs.getincrementaldecoder(state["encoding"])(errors="replace")
        try:
            while device.is_open:
                data = device.read(min(device.in_waiting or 1, 16384))
                if data:
                    with self.lock:
                        state["rx"] += len(data)
                        self.activity.emit(self.id, "rx", decoder.decode(data), data, port=state["port"])
        except Exception as exc:
            with self.lock:
                if self.connections.get(key) is state:
                    state["error"] = str(exc)
                    self.activity.emit(self.id, "error", str(exc), port=state["port"])
        finally:
            with self.lock:
                if self.connections.get(key) is state:
                    del self.connections[key]
                    if self.default_port == key:
                        self.default_port = None
                    device.close()
                    self.resources.release(state["port"], self.id)

    def disconnect(self, port=""):
        with self.lock:
            key = port.upper() if port else self.default_port
            state = self.connections.pop(key, None)
            if state is None:
                if port:
                    raise ValueError(f"串口 {port} 未连接")
                return self.status()
            if self.default_port == key:
                self.default_port = None
            state["device"].close()
        if state["worker"] and state["worker"] is not threading.current_thread():
            state["worker"].join(3)
        self.resources.release(state["port"], self.id)
        return self.status()

    def send(self, text="", hex_mode=False, newline="CRLF", port=""):
        endings = {"CRLF": "\r\n", "LF": "\n", "CR": "\r", "NONE": ""}
        if newline not in endings:
            raise ValueError("无效的结尾选项")
        with self.lock:
            key = port.upper() if port else self.default_port
            state = self.connections.get(key)
            if state is None:
                raise ValueError(f"串口 {port or '默认端口'} 尚未连接")
            data = bytes.fromhex(text) if hex_mode else (text + endings[newline]).encode(state["encoding"])
            sent = state["device"].write(data)
            state["tx"] += sent
            self.activity.emit(self.id, "tx", data.decode(state["encoding"], errors="replace"), data, port=state["port"])
            if sent != len(data):
                raise IOError(f"仅发送 {sent}/{len(data)} 字节")
            return dict(sent=sent, port=state["port"])

    def close(self):
        while True:
            with self.lock:
                port = next((state["port"] for state in self.connections.values()), None)
            if port is None:
                break
            self.disconnect(port)
