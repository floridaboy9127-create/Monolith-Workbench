# Monolith-Workbench
Monolith Workbench

A genuine what-you-see-is-what-you-get document editor featuring a single paginated canvas with TFM fidelity and LaTeX PDF geometry, bidirectional fidelity meaning the canvas honors LaTeX PDF geometry and the PDF export honors canvas layout.

Why I built this

I needed to write a publication-grade document, and my only real option was spending months learning LaTeX markup before I could even start writing. Instead of burning months learning a new markup language just to format a document, I built this app.

Monolith Workbench lets you edit directly on a single paginated canvas that matches real TeX Font Metrics and LaTeX PDF page geometry in real time. For standard writing and layout, you get the output quality of LaTeX without having to write raw markup or wait on compile cycles. When you need full raw markup control, the LaTeX block button acts as an escape hatch into the entire LaTeX ecosystem, which runs through standard compilation.

How it works

The app runs on a modular stack with custom Tkinter components, tying together a project manager, a local LaTeX compiler, and a PDF viewer over a fast rendering engine. Edits on the canvas match exact PDF geometry, and exported PDFs match the canvas layout.

Setup

You will need Python 3, Tkinter, and a local TeX distribution (TeX Live, MiKTeX, or MacTeX) in your PATH.

Once you clone the repo, install the dependencies and run the app:

pip install -r requirements.txt
python main.py

Contributing

If you run into bugs, spot performance issues, or want to build out features, feel free to open an issue or submit a pull request.
