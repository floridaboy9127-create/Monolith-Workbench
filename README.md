# Monolith-Workbench
Monolith Workbench

A genuine what-you-see-is-what-you-get document editor featuring a single paginated canvas with TFM fidelity and LaTeX PDF geometry, bidirectional fidelity meaning the canvas honors LaTeX PDF geometry and the PDF export honors canvas layout.

Why I built this

I needed to write a publication-grade document, and my only real option was spending months learning LaTeX markup before I could even start writing. Instead of burning months learning a new markup language just to format a document, I built this app.

Monolith Workbench lets you edit directly on a single paginated canvas that matches real TeX Font Metrics and LaTeX PDF page geometry in real time. For standard writing and layout, you get the output quality of LaTeX without having to write raw markup or wait on compile cycles. When you need full raw markup control, the LaTeX block button acts as an escape hatch into the entire LaTeX ecosystem, which runs through standard compilation.

How it works

The app runs on a modular stack with custom PySide6 components, tying together a project manager, a local LaTeX compiler, and a PDF viewer over a fast rendering engine. Edits on the canvas match exact PDF geometry, and exported PDFs match the canvas layout.

What you need

You will need Python 3.14 and a TeX distribution (TeX Live, MiKTeX, or MacTeX) in your PATH. It is tested on 64 bit Windows with MiKTeX.

A full TeX Live or MacTeX install already has every LaTeX package the app uses. With MiKTeX or a smaller install, add these: lm, lm-math, amsmath, amsfonts, mathtools, geometry, graphics, xcolor, pgf, eso-pic, zref, ulem, fancybox, hyperref, fontspec, unicode-math, preview, url and natbib.

If you want to pull text out of scanned PDFs, install Tesseract too.

On Linux you also need libxcb-cursor0. Install libportaudio2 for dictation, Speech Dispatcher for read aloud, and libsecret-tools for saved research API keys.

Setup

Clone the repo, install the dependencies and run the app:

    git clone https://github.com/floridaboy9127-create/Monolith-Workbench.git
    cd Monolith-Workbench
    python -m pip install -r requirements.txt
    python -m monolith_qt.app

On Mac or Linux you may need to type python3 instead of python.

Dictation downloads its speech model the first time you use it, and it is not available on Intel Macs. Importing a LaTeX project as compiled pages does not work when running from source.

Contributing

If you run into bugs, spot performance issues, or want to build out features, feel free to open an issue or submit a pull request.
