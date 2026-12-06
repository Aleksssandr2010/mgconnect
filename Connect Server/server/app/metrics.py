import threading
from collections import defaultdict

from .hub import hub


class Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = defaultdict(int)
        self.latency_sum = defaultdict(float)
        self.buckets = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5)
        self.hist = defaultdict(lambda: [0] * (len(self.buckets) + 1))
        self.counters = defaultdict(int)

    def observe(self, route: str, status: int, seconds: float):
        with self.lock:
            self.requests[(route, status)] += 1
            self.latency_sum[route] += seconds
            h = self.hist[route]
            for i, b in enumerate(self.buckets):
                if seconds <= b:
                    h[i] += 1
            h[-1] += 1

    def inc(self, name: str, n: int = 1):
        with self.lock:
            self.counters[name] += n

    def render(self, gauges: dict) -> str:
        out = []
        with self.lock:
            for (route, status), n in sorted(self.requests.items()):
                out.append(f'connect_http_requests_total{{route="{route}",status="{status}"}} {n}')
            for route, h in sorted(self.hist.items()):
                for i, b in enumerate(self.buckets):
                    out.append(f'connect_http_seconds_bucket{{route="{route}",le="{b}"}} {h[i]}')
                out.append(f'connect_http_seconds_bucket{{route="{route}",le="+Inf"}} {h[-1]}')
                out.append(f'connect_http_seconds_sum{{route="{route}"}} {self.latency_sum[route]:.4f}')
                out.append(f'connect_http_seconds_count{{route="{route}"}} {h[-1]}')
            for k, v in sorted(self.counters.items()):
                out.append(f"connect_{k}_total {v}")
        with hub.lock:
            out.append(f"connect_ws_connections {sum(len(s) for d in hub.conns.values() for s in d.values())}")
        for k, v in gauges.items():
            out.append(f"{k} {v}")
        return "\n".join(out) + "\n"


metrics = Metrics()
