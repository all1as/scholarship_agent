"""Eval v1. Plaintext of the sealed split stays in memory."""
import csv
import json
import os
from hashlib import sha256
from pathlib import Path

from cryptography.fernet import Fernet
from dotenv import load_dotenv

from .runner import GT, load_labels, visible_ids

EVAL = GT.parent


def lines(path):
    return [json.loads(s) for s in path.read_text(encoding="utf-8-sig").splitlines() if s.strip()]


def read_csv(path):
    with path.open(encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def dataset(full):
    labels = load_labels()
    questions = lines(EVAL / "queries/visible.jsonl")
    pairs = lines(GT / "duplicates.jsonl")
    if full:
        load_dotenv(EVAL.parent / ".env")
        if not os.getenv("HELDOUT_KEY"):
            raise SystemExit("Для --full необходим исходный HELDOUT_KEY в .env")
        sealed = EVAL / "heldout"
        data = Fernet(os.environ["HELDOUT_KEY"].encode()).decrypt((sealed / "heldout.enc").read_bytes())
        if sha256(data).hexdigest() != (sealed / "SHA256").read_text().split()[0]:
            raise ValueError("heldout SHA256 mismatch")
        for line in data.decode("utf-8-sig").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            for key in ("data", "record", "item", "payload", "value"):
                if isinstance(row.get(key), dict) and "id" in row[key]:
                    row = row[key]
                    break
            if "application_deadlines" in row:
                labels[row["id"]] = row
            elif "turns" in row:
                questions.append(row)
            elif "name_a" in row:
                pairs.append(row)
            else:
                raise ValueError("unknown heldout record structure")
    ids = {x["id"] for x in read_csv(GT / "split.csv")} if full else visible_ids()
    if (set(labels) != ids or len(questions) != (120 if full else 81)
            or len(pairs) != (38 if full else 29)
            or any(len({r["id"] for r in rows}) != len(rows) for rows in (questions, pairs))):
        raise ValueError("unexpected eval v1 split")
    return labels, questions, pairs, lines(GT / "conflicts.jsonl"), read_csv(GT / "reference_list.csv")
