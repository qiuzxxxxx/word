"""Play pronunciation through a separate Windows system-voice process."""

import base64
import ctypes
import json
from math import log2
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Lock, Thread


_VOICE_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Speech
$speech = [System.Speech.Synthesis.SpeechSynthesizer]::new()
try {
    $speech.SetOutputToDefaultAudioDevice()
    $voices = @($speech.GetInstalledVoices() | Where-Object {
        $_.Enabled -and $_.VoiceInfo.Culture.TwoLetterISOLanguageName -eq 'en'
    })
    while ($null -ne ($line = [Console]::ReadLine())) {
        $stage = 'read request'
        try {
            $request = ConvertFrom-Json -InputObject $line
            $stage = 'cancel'
            $speech.SpeakAsyncCancelAll()
            if ($request.text.Trim().Length -ne 0) {
                if ($voices.Count -eq 0) {
                    [Console]::WriteLine('NoEnglishVoice')
                    continue
                }
                $selected = $voices | Where-Object {
                    $_.VoiceInfo.Culture.Name -eq $request.culture
                } | Select-Object -First 1
                if ($null -eq $selected) { $selected = $voices[0] }
                $stage = 'select voice'
                if ($speech.Voice.Name -ne $selected.VoiceInfo.Name) {
                    $speech.SelectVoice($selected.VoiceInfo.Name)
                }
                $speech.Rate = $request.rate
                $stage = 'speak'
                $null = $speech.SpeakAsync($request.text)
            }
            [Console]::WriteLine('OK')
        } catch {
            $errorInfo = $_.Exception.GetBaseException()
            [Console]::WriteLine("$stage / $($errorInfo.GetType().Name) / $($errorInfo.HResult.ToString('X8'))")
        }
    }
} finally {
    $speech.SpeakAsyncCancelAll()
    $speech.Dispose()
}
'''
_VOICE_COMMAND = base64.b64encode(_VOICE_SCRIPT.encode('utf-16le')).decode('ascii')


def _read_replies(output, replies):
    try:
        for reply in output:
            replies.put(reply.strip())
    finally:
        output.close()
        replies.put('VoiceWorkerExited')


def _start_voice_worker():
    buffer = ctypes.create_unicode_buffer(32768)
    system = ctypes.windll.kernel32
    length = system.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise OSError('Windows system directory is unavailable')
    system_dir = Path(buffer.value)
    executable = system_dir / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'
    args = [str(executable), '-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand', _VOICE_COMMAND]

    old_dll_dir = None
    if getattr(sys, 'frozen', False):
        length = system.GetDllDirectoryW(len(buffer), buffer)
        if length >= len(buffer):
            raise OSError('Windows DLL path is too long')
        old_dll_dir = buffer.value if length else ''
        if not system.SetDllDirectoryW(None):
            raise OSError('Could not restore the Windows DLL search order')
    try:
        process = subprocess.Popen(
            args, cwd=system_dir, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, encoding='utf-8', creationflags=subprocess.CREATE_NO_WINDOW,
        )
    finally:
        if old_dll_dir is not None:
            system.SetDllDirectoryW(old_dll_dir or None)

    replies = Queue()
    Thread(target=_read_replies, args=(process.stdout, replies), name='speech-replies', daemon=True).start()
    return process, replies


class WindowsSpeech:
    def __init__(self):
        self._lock = Lock()
        self._process = None
        self._replies = None
        self._last_command = 0

    def update(self, text, accent, rate, command):
        if (not isinstance(text, str) or len(text) > 4000 or accent not in ('us', 'uk')
                or type(rate) not in (int, float) or not 0.5 <= rate <= 2.0
                or type(command) not in (int, float) or not 0 < command < 1e16):
            return False

        with self._lock:
            if command <= self._last_command:
                return False  # A newer play or stop call reached the bridge first.
            self._last_command = command
            try:
                if self._process is None or self._process.poll() is not None:
                    if not text.strip():
                        return True
                    self._process, self._replies = _start_voice_worker()
                payload = {'text': text, 'culture': 'en-GB' if accent == 'uk' else 'en-US',
                           'rate': round(10 * log2(rate))}
                self._process.stdin.write(json.dumps(payload) + '\n')
                self._process.stdin.flush()
                reply = self._replies.get(timeout=6)
                if reply == 'OK':
                    return True
                print(f'Windows 发音失败：{reply}')
            except (OSError, Empty, ValueError) as error:
                if self._process is not None and self._process.poll() is None:
                    self._process.kill()
                print(f'Windows 发音进程失败：{type(error).__name__}')
            return False
