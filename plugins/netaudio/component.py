"""以太网双向 PCM：组件创建时不打开设备或发送网络数据。"""
import audioop
from collections import deque
import ipaddress
import socket
import struct
import threading
import time

from core import field

RATE = 8000
FRAME = 320
HEADER = struct.Struct('!2sBBI')
MAX_BUFFER = FRAME * 5


def pack_audio(sequence, pcm):
    if len(pcm) != FRAME:
        raise ValueError('音频包必须包含 320 字节 PCM')
    return HEADER.pack(b'EA', 1, 1, sequence & 0xffffffff) + pcm


def unpack_audio(packet):
    if len(packet) != HEADER.size + FRAME:
        raise ValueError('音频包长度错误')
    magic, version, kind, sequence = HEADER.unpack_from(packet)
    if (magic, version, kind) != (b'EA', 1, 1):
        raise ValueError('音频包协议错误')
    return sequence, packet[HEADER.size:]


class NetworkAudio:
    id = 'netaudio'
    name = '网线语音通话'
    description = '电脑麦克风及扬声器通过 UDP 与开发板双向通话，需板端音频服务。'
    actions = {
        'status': dict(label='通话状态', read_only=True, destructive=False, fields=[]),
        'devices': dict(label='列出音频设备', read_only=True, destructive=False, fields=[]),
        'start': dict(label='开始通话', read_only=False, destructive=True, fields=[
            field('host', '开发板 IPv4', '169.254.180.100'),
            field('port', 'UDP 端口', 5003, kind='int'),
            field('input_device', '麦克风设备编号（-1 为默认）', -1, kind='int'),
            field('output_device', '扬声器设备编号（-1 为默认）', -1, kind='int')]),
        'stop': dict(label='结束通话', read_only=False, destructive=True, fields=[]),
    }

    def __init__(self, activity, resources):
        self.activity, self.resources = activity, resources
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread = None
        self.state = 'idle'
        self.error = ''
        self.sent = self.received = self.dropped = self.lost = 0
        self.last_received = 0.0
        self.input_rate = self.output_rate = 0

    def status(self):
        with self.lock:
            return dict(state=self.state, connected=bool(self.state == 'running' and self.last_received and time.monotonic()-self.last_received < 3),
                        sent=self.sent, received=self.received, dropped=self.dropped, lost=self.lost,
                        input_rate=self.input_rate, output_rate=self.output_rate, error=self.error)

    def devices(self):
        import sounddevice as sd
        return dict(devices=[dict(index=i, name=d['name'], inputs=d['max_input_channels'],
                                  outputs=d['max_output_channels'], default_rate=d['default_samplerate'])
                             for i, d in enumerate(sd.query_devices())], default=list(sd.default.device))

    def start(self, host='169.254.180.100', port=5003, input_device=-1, output_device=-1):
        host = str(ipaddress.IPv4Address(host))
        if not 1 <= port <= 65535:
            raise ValueError('端口必须为 1–65535')
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError('音频通话已运行')
            self.state, self.error = 'running', ''
            self.sent = self.received = self.dropped = self.lost = 0
            self.last_received = 0.0
            self.stop_event.clear()
            self.thread = threading.Thread(target=self._run, args=(host, port, input_device, output_device), daemon=True)
            self.thread.start()
        return self.status()

    def stop(self):
        self.stop_event.set()
        thread = self.thread
        if thread and thread is not threading.current_thread():
            thread.join(4)
            if thread.is_alive():
                raise RuntimeError('音频线程尚未退出，设备仍被占用')
        return self.status()

    def close(self):
        self.stop()

    def _run(self, host, port, input_device, output_device):
        acquired = []
        streams = []
        sock = None
        try:
            import sounddevice as sd
            input_device = sd.default.device[0] if input_device < 0 else input_device
            output_device = sd.default.device[1] if output_device < 0 else output_device
            if input_device is None or output_device is None or input_device < 0 or output_device < 0:
                raise RuntimeError('没有可用的麦克风或扬声器')
            for resource in (f'AUDIO:INPUT:{input_device}', f'AUDIO:OUTPUT:{output_device}'):
                self.resources.acquire(resource, self.id)
                acquired.append(resource)
            self.input_rate = int(sd.query_devices(input_device)['default_samplerate'])
            self.output_rate = int(sd.query_devices(output_device)['default_samplerate'])
            if min(self.input_rate, self.output_rate) <= 0:
                raise RuntimeError('音频设备采样率无效')
            tx = deque(maxlen=5)
            playback = bytearray()
            audio_lock = threading.Lock()
            mic_pending = bytearray()
            mic_state = None
            out_state = None
            sequence = 0
            last_seq = None
            max_play = max(2, self.output_rate * 2 // 5)  # 最多 200 ms。

            def record(indata, frames, time_info, status):
                nonlocal mic_state
                pcm, mic_state = audioop.ratecv(bytes(indata), 2, 1, self.input_rate, RATE, mic_state)
                with audio_lock:
                    mic_pending.extend(pcm)
                    while len(mic_pending) >= FRAME:
                        if len(tx) == tx.maxlen:
                            self.dropped += 1
                        tx.append(bytes(mic_pending[:FRAME]))
                        del mic_pending[:FRAME]

            def play(outdata, frames, time_info, status):
                needed = frames * 2
                with audio_lock:
                    count = min(needed, len(playback))
                    data = bytes(playback[:count])
                    del playback[:count]
                outdata[:] = data + bytes(needed-count)

            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect((host, port))
            sock.settimeout(0.01)
            streams.append(sd.RawInputStream(device=input_device, samplerate=self.input_rate, channels=1,
                                              dtype='int16', callback=record))
            streams.append(sd.RawOutputStream(device=output_device, samplerate=self.output_rate, channels=1,
                                               dtype='int16', callback=play))
            for stream in streams:
                stream.start()
            while not self.stop_event.is_set():
                with audio_lock:
                    batch = list(tx)
                    tx.clear()
                for pcm in batch:
                    sock.send(pack_audio(sequence, pcm))
                    sequence = (sequence + 1) & 0xffffffff
                    self.sent += 1
                try:
                    packet = sock.recv(2048)
                except socket.timeout:
                    continue
                try:
                    rx_seq, pcm = unpack_audio(packet)
                except ValueError:
                    self.dropped += 1
                    continue
                if last_seq is not None and time.monotonic() - self.last_received > 3:
                    last_seq = None
                if last_seq is not None:
                    delta = (rx_seq - last_seq) & 0xffffffff
                    if delta == 0 or delta >= 0x80000000:
                        self.dropped += 1
                        continue
                    self.lost += delta - 1
                last_seq = rx_seq
                converted, out_state = audioop.ratecv(pcm, 2, 1, RATE, self.output_rate, out_state)
                with audio_lock:
                    playback.extend(converted)
                    if len(playback) > max_play:
                        del playback[:len(playback)-max_play]
                        self.dropped += 1
                self.received += 1
                self.last_received = time.monotonic()
        except Exception as exc:
            with self.lock:
                self.error = f'{type(exc).__name__}: {exc}'
                self.state = 'failed'
        finally:
            for stream in reversed(streams):
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
            if sock:
                sock.close()
            for resource in reversed(acquired):
                self.resources.release(resource, self.id)
            with self.lock:
                if self.state != 'failed':
                    self.state = 'idle'
