"""Print word, sentence and character counts of the text on stdin as JSON."""
import json
import re
import sys

text = sys.stdin.read()
print(
    json.dumps(
        {
            "words": len(text.split()),
            "sentences": len([s for s in re.split(r"[.!?]+", text) if s.strip()]),
            "characters": len(text),
        }
    )
)
