# SPDX-License-Identifier: Apache-2.0
"""Log body formats, suite Q attributes, planted text pools and the value tables they use.

Everything here is a pure function of (seed tables, seed integer); per-row choices are keyed hashes in gen.py.
Generated bodies are ASCII and satisfy invariants I-1..I-5 of docs/data-generation.md section 3.3:
  * `logtype` and `ws:access` appear (as adjacent tokens) only in the literal `logtype=ws:access` of access lines;
  * `level` followed by `error` appears only in the literal `"level":"ERROR"` of json-level bodies;
  * every body has a word character; JSON bodies always carry a non-empty level.
"""
import hashlib
import json
import re

# ---- formats -------------------------------------------------------------------------------------------------------
PLAIN, ACCESS, JSON_LEVEL, JSON_LOGLEVEL = 0, 1, 2, 3
FORMAT_NAMES = {PLAIN: "plain", ACCESS: "access", JSON_LEVEL: "json-level", JSON_LOGLEVEL: "json-LOG_LEVEL"}

# service -> share of its logs written as access lines (the proxy's lines are all request logs; a share of the
# frontend's logs are its request logs, the tier parameter `frontend_access_share` sets that share)
ACCESS_SERVICES = ("frontend-proxy", "frontend")
JSON_LEVEL_SERVICES = ("product-catalog", "checkout", "payment")          # Go and Node services
JSON_LOGLEVEL_SERVICES = {"ad": "oteldemo.AdService",                       # Java
                          "recommendation": "recommendation_server"}       # Python

# ---- suite Q attributes --------------------------------------------------------------------------------------------
REGIONS = [("us-east-1", 30), ("us-east-2", 20), ("us-west-2", 25), ("eu-west-1", 15), ("ap-southeast-2", 10)]
NAMESPACE_OF = {
    "frontend-proxy": "shop-edge", "frontend": "shop-edge", "frontend-web": "shop-edge", "image-provider": "shop-edge",
    "product-catalog": "shop-catalog", "recommendation": "shop-catalog", "ad": "shop-catalog",
    "cart": "shop-orders", "checkout": "shop-orders", "quote": "shop-fulfillment", "shipping": "shop-fulfillment",
    "payment": "shop-payments", "currency": "shop-payments", "accounting": "shop-payments",
    "fraud-detection": "shop-payments",
    "kafka": "shop-messaging", "email": "shop-messaging",
    "otelcol-contrib": "shop-platform", "flagd": "shop-platform", "telemetry-docs": "shop-platform",
    "load-generator": "shop-loadgen",
}
DEFAULT_NAMESPACE = "shop-platform"  # services not listed above; 8 namespaces in total
LOGTYPE_OF = {"accounting": "audit", "fraud-detection": "audit", "email": "audit",
              "kafka": "system", "otelcol-contrib": "system", "flagd": "system", "image-provider": "system"}
DEFAULT_LOGTYPE = "app"

# HTTP status codes drawn for a share of access lines (overall % of access lines); the rest keep the seed status
STATUS_MIX = [(201, 1.0), (204, 0.8), (301, 0.3), (302, 1.2), (304, 2.0), (400, 1.2), (401, 0.6), (403, 0.4),
              (404, 2.5), (408, 0.2), (429, 0.3), (500, 0.6), (502, 0.3), (503, 0.4), (504, 0.2), (0, 0.2)]


def level_of(sev_number: int) -> str:
    """OTel severity number -> one of 5 levels (0 = unset is INFO)."""
    if 1 <= sev_number <= 8:
        return "DEBUG"
    if 13 <= sev_number <= 16:
        return "WARN"
    if 17 <= sev_number <= 20:
        return "ERROR"
    if sev_number >= 21:
        return "FATAL"
    return "INFO"


# ---- seed message sanitising ----------------------------------------------------------------------------------------
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_LOGTYPE = re.compile(r"logtype", re.I)
_WSACCESS = re.compile(r"ws:access", re.I)
_LVL_ERR = re.compile(r"(^|[^A-Za-z0-9_])(level)([^A-Za-z0-9_]+error)", re.I)
_WORD = re.compile(r"[A-Za-z0-9_]")


def sanitize(msg: str) -> str:
    """ASCII, no control characters, no token sequences reserved for the literals of I-2 and I-3, a word character."""
    s = (msg or "").encode("ascii", "replace").decode("ascii")
    s = _CTRL.sub(" ", s)
    s = _LOGTYPE.sub("log type", s)
    s = _WSACCESS.sub("ws access", s)
    s = _LVL_ERR.sub(lambda m: m.group(1) + "lvl" + m.group(3), s)
    if not _WORD.search(s):
        s = ("empty log record " + s).rstrip()
    return s


def json_escape(s: str) -> str:
    return json.dumps(s, ensure_ascii=True)[1:-1]


# ---- request fields of access lines ---------------------------------------------------------------------------------
# Envoy access lines of the demo's proxy:
# [ts] "METHOD PATH PROTO" STATUS FLAGS DETAILS TERM "FAIL" BYTES_RX BYTES_TX DURATION UPSTREAM "XFF" "UA" ...
_ENVOY = re.compile(r'^\[[^\]]*\] "(\S+) (\S+)[^"]*" (\d+) \S+ \S+ \S+ "[^"]*" (\d+) (\d+) (\d+) \S+ "[^"]*" "([^"]*)"')
_URI_BAD = re.compile(r'[\s"\\]')


def parse_envoy(body: str):
    m = _ENVOY.match(body or "")
    if not m:
        return None
    meth, path, st, _rx, tx, dur, _ua = m.groups()
    return meth, clean_uri(path), int(st), int(tx), int(dur)


def clean_uri(p: str) -> str:
    p = (p or "/").encode("ascii", "replace").decode("ascii")
    p = _URI_BAD.sub("", p)
    return p if p.startswith("/") else "/" + p


# ---- user agents ----------------------------------------------------------------------------------------------------
_UA_TEMPLATES = [
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/{a}.0.{b}.{c} Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{a}.0.{b}.{c} Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_{d}) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/{e}.{d} Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:{a}.0) Gecko/20100101 Firefox/{a}.0",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_{d} like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.{d} Mobile/15E148 Safari/604.1",
    "python-requests/2.{f}.{d}",
]


def user_agents(seed: int, n: int = 3000):
    out, seen, i = [], set(), 0
    while len(out) < n:
        h = hashlib.blake2b(f"obgen-ua:{seed}:{i}".encode(), digest_size=16).digest()
        i += 1
        t = _UA_TEMPLATES[h[0] % len(_UA_TEMPLATES)]
        ua = t.format(a=100 + h[1] % 40, b=4000 + int.from_bytes(h[2:4], "big") % 3000, c=h[4] % 250,
                      d=h[5] % 10, e=14 + h[6] % 5, f=20 + h[7] % 13)
        if ua not in seen:
            seen.add(ua)
            out.append(ua)
    return out


# ---- planted text pools ---------------------------------------------------------------------------------------------
# Tokens use letters that are not hex digits and no vowels, so they never occur inside hex ids, UUIDs, words or the
# seed vocabulary (checked against the seed corpus when the pools are built).
_FIRST = "ghjkmnpqrstvwxyz"
_REST = "ghjkmnpqrstvwxyz23456789"

TERM_RATES = (0.0001, 0.001, 0.01)      # selectivity classes; per term
TERMS_PER_CLASS = 10                    # 8 rotation + 1 first-run + 1 cold
PHRASE_RATES = (0.0001, 0.001, 0.01)
PHRASES_PER_CLASS = 6                   # 4 rotation + 1 first-run + 1 cold
FRAG_RATES = (0.001, 0.01)
FRAGS_PER_CLASS = 5                     # 4 rotation + 1 reserved
REGEX_RATE = 0.002                      # per regex token option
REGEX_LITERALS = 7
REGEX_FAMILIES = 2                      # token = prefix + digit + suffix; pattern prefix[0-9]suffix


def _token(seed, kind, i, n=9):
    h = hashlib.blake2b(f"obgen-plant:{seed}:{kind}:{i}".encode(), digest_size=32).digest()
    return _FIRST[h[0] % len(_FIRST)] + "".join(_REST[b % len(_REST)] for b in h[1:n])


class Planted:
    """The planted vocabulary: token table, draw groups and the derived pool lists."""

    def __init__(self, seed: int, corpus_lower: str):
        used = set()

        def fresh(kind, n=9):
            i = 0
            while True:
                t = _token(seed, kind, i, n)
                i += 1
                if t not in used and t not in corpus_lower:
                    used.add(t)
                    return t
        self.strings = []           # token table: id -> text inserted (without the leading space)
        self.groups = []            # draw groups: (name, rate, [token id per option] or family spec)
        self.terms, self.phrases, self.frags = [], [], []
        for ci, rate in enumerate(TERM_RATES):
            ids = []
            for _ in range(TERMS_PER_CLASS):
                ids.append(self._add(fresh("term")))
            self.groups.append((f"term{ci}", rate, ids))
            self.terms.append([self.strings[i] for i in ids])
        for ci, rate in enumerate(PHRASE_RATES):
            ids = []
            for _ in range(PHRASES_PER_CLASS):
                ids.append(self._add(fresh("phrase") + " " + fresh("phrase")))
            self.groups.append((f"phrase{ci}", rate, ids))
            self.phrases.append([self.strings[i] for i in ids])
        for ci, rate in enumerate(FRAG_RATES):
            ids = []
            for _ in range(FRAGS_PER_CLASS):
                ids.append(self._add(fresh("frag", 8)))
            self.groups.append((f"frag{ci}", rate, ids))
            self.frags.append([self.strings[i] for i in ids])
        lit = [self._add(fresh("rx")) for _ in range(REGEX_LITERALS)]
        self.rx_literals = [self.strings[i] for i in lit]
        self.rx_families = []
        fam_opts = []
        for _ in range(REGEX_FAMILIES):
            p, s = fresh("rxp", 5), fresh("rxs", 5)
            ids = [self._add(f"{p}{d}{s}") for d in range(10)]
            self.rx_families.append((p, s))
            fam_opts.append(ids)
        # one group: options 0..6 literals, 7..8 families (the digit is drawn separately)
        self.groups.append(("regex", REGEX_RATE, lit + [("family", f) for f in fam_opts]))

    def _add(self, s):
        self.strings.append(s)
        return len(self.strings) - 1

    # pools in params.yaml terms: rotation lists and reserved elements -------------------------------------------
    def pool_lists(self):
        hot_terms = [t for cls in self.terms for t in cls[:8]]
        hot_phr = [p for cls in self.phrases for p in cls[:4]]
        hot_frag = [f for cls in self.frags for f in cls[:4]]
        L, (f0, f1) = self.rx_literals, self.rx_families
        fam = [f"{p}[0-9]{s}" for p, s in (f0, f1)]
        hot_rx = [L[0], f"{L[1]}|{L[2]}", fam[0], L[3], fam[1], L[4]]
        return {
            "fulltext_terms": hot_terms, "phrases": hot_phr, "like_fragments": hot_frag, "regexes": hot_rx,
            "reserved": {
                "first_run": {"fulltext_terms": [cls[8] for cls in self.terms],
                              "phrases": [cls[4] for cls in self.phrases],
                              "like_fragments": [self.frags[0][4]], "regexes": [L[5]]},
                "cold": {"fulltext_terms": [cls[9] for cls in self.terms],
                         "phrases": [cls[5] for cls in self.phrases],
                         "like_fragments": [self.frags[1][4]], "regexes": [L[6]]},
            },
        }

    def patterns(self):
        """Every planted pattern the data check measures: (kind, text). Regex patterns are RE2 on lowercased bodies."""
        out = []
        for cls in self.terms:
            out += [("substr", t) for t in cls]
        for cls in self.phrases:
            out += [("substr", p) for p in cls]
        for cls in self.frags:
            out += [("substr", f) for f in cls]
        pl = self.pool_lists()
        rx = pl["regexes"] + pl["reserved"]["first_run"]["regexes"] + pl["reserved"]["cold"]["regexes"]
        out += [("regex", r) for r in rx]
        return out

    def describe(self):
        return {"term_rates": TERM_RATES, "terms_per_class": TERMS_PER_CLASS, "phrase_rates": PHRASE_RATES,
                "phrases_per_class": PHRASES_PER_CLASS, "frag_rates": FRAG_RATES, "frags_per_class": FRAGS_PER_CLASS,
                "regex_rate_per_option": REGEX_RATE, "regex_literals": REGEX_LITERALS,
                "regex_families": REGEX_FAMILIES, "tokens": self.strings}
