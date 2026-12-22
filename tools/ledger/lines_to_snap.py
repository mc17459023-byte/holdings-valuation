"""Turn claude-artifacts as_file exports (one JSON object per line: id, data, ...) into the snap/<collection>/<id>.json layout."""
import json, os, sys
out = sys.argv[1]
for spec in sys.argv[2:]:
    col, path, *fixed = spec.split("=")
    os.makedirs(os.path.join(out, col), exist_ok=True)
    n = 0
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line: continue
        o = json.loads(line)
        did = fixed[0] if fixed else o["id"]
        with open(os.path.join(out, col, did + ".json"), "w", encoding="utf-8") as f:
            json.dump(o["data"], f, ensure_ascii=False)
        n += 1
    print(col, n)
