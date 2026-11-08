# A short user manual

[`user_manual.pdf`](user_manual.pdf) is a short manual for everyone in the F9 group, in plain English and with
pictures: what F9 Swarm is and how it works, how to set it up, and how to use it. It needs no knowledge of AI.
The full reference is the documentation in [`docs/`](../docs/index.md).

Build it with `make` here (latexmk and pdflatex, as on the F9 pcs); `make clean` removes the build files.

- `user_manual.tex`: the text, and the pictures, drawn with TikZ.
- `images/`: screenshots of the website, taken from a demo swarm with example posts. The pledge page and the logo
  come from `../docs/images/`.
