---
name: summarize-text
description: Summarize a block of text or a file into a few bullet points. Use when the user asks to summarize, condense, TL;DR, or give the gist of some text or a document.
metadata:
  hollow-triggers: "\\b(summari[sz]e|tl;?dr|gist|condense)\\b"
---

# Summarize text

1. Get the text: from the user's message, or `Read` the file they named.
2. Write 3 to 5 bullets, each one sentence, most important first.
3. End with one line starting `Takeaway:` giving the single most useful point.

Keep the user's terminology. Do not add facts that are not in the text.
