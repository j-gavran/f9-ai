# Build the manual: `make` writes user_manual.pdf, `make clean` removes the build files and keeps the PDF.
user_manual.pdf: user_manual.tex map.tex $(wildcard images/*.png) images/f9ai.pdf
	latexmk -pdf -interaction=nonstopmode -halt-on-error user_manual.tex

clean:
	latexmk -c
	rm -f user_manual.listing build.log

.PHONY: clean
