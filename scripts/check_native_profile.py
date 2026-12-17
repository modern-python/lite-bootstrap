import base64
import gzip
from pathlib import Path
import sys

def fields(data):
    i = 0

    def varint():
        nonlocal i
        value = shift = 0
        while True:
            byte = data[i]
            i += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
            shift += 7

    while i < len(data):
        tag = varint()
        kind = tag & 7
        if kind == 0:
            value = varint()
        elif kind == 2:
            n = varint()
            value = data[i : i + n]
            i += n
        elif kind in (1, 5):
            n = 8 if kind == 1 else 4
            value = data[i : i + n]
            i += n
        else:
            raise ValueError(f"Unknown wire type {kind}")
        yield tag >> 3, value

sample_count = 0
for line in Path(sys.argv[1]).read_text().splitlines():
    if line.startswith("PROFILE "):
        _, encoding, encoded = line.split()
        raw = base64.b64decode(encoded)
        print("encoding:", encoding, "compressed bytes:", len(raw))
        push = gzip.decompress(raw) if encoding == "gzip" else raw
        for key, series in fields(push):
            if key != 1:
                continue
            for key, sample in fields(series):
                if key != 2:
                    continue
                for key, profile in fields(sample):
                    if key == 1:
                        count = sum(k == 2 for k, v in fields(gzip.decompress(profile) if profile.startswith(bytes.fromhex("1f8b")) else profile))
                        print("sample entries:", count)
                        sample_count += count

print("Total profile sample entries:", sample_count)
if not sample_count:
    raise SystemExit("Profiling smoke failed: no samples in uploaded profiles")
