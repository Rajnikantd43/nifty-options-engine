"""Bounded, credential-free HTTPS reachability probe after a resume.

One daemon probe may be outstanding; a stuck OS DNS call cannot accumulate
workers. Reachability is not authentication and never marks a source healthy.
"""
import threading
import time
import urllib.request
import urllib.error


def https_reachable():
    try:
        request = urllib.request.Request("https://api.upstox.com", method="HEAD")
        with urllib.request.urlopen(request, timeout=2):
            return True
    except urllib.error.HTTPError:
        return True  # TLS + HTTP response, not a successful broker login
    except Exception:
        return False


class ConnectivityProbe:
    def __init__(self, transport=https_reachable):
        self.transport = transport
        self.done = threading.Event()
        self.worker = None
        self.result = False
        self.finished_at = None

    def __call__(self):
        if self.worker is None:
            def run():
                try:
                    self.result = bool(self.transport())
                except Exception:
                    self.result = False
                finally:
                    self.finished_at = time.monotonic()
                    self.done.set()
            self.worker = threading.Thread(target=run, name="resume-connectivity", daemon=True)
            self.worker.start()
        if not self.done.wait(2.5):
            return False
        result = self.result and self.finished_at is not None and time.monotonic() - self.finished_at <= 5
        self.worker = None
        self.done.clear()
        return result
