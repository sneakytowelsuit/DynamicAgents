---
name: text-stats
description: Count the words, sentences and characters in a piece of text. Use when the user asks for a word count, reading time or basic statistics of some text.
allowed-tools: mcp__skills__text_stats__word_stats
metadata:
  hollow-triggers: "\\b(word count|how many words|reading time|text statistics)\\b"
---

# Text stats

Call the typed tool `mcp__skills__text_stats__word_stats` with `text`. It returns JSON with the
word, sentence and character counts. The tool is a script shipped inside this remote skill, so
a `strict` source (the default) holds the skill until a reviewer approves it, and again whenever
any of its files change.
