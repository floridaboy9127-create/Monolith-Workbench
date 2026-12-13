# Monolith-Workbench
Monolith Workbench

A genuine what-you-see-is-what-you-get document editor featuring a single paginated canvas with TFM fidelity and LaTeX PDF geometry, bidirectional fidelity meaning the canvas honors LaTeX PDF geometry and the PDF export honors canvas layout.

Why I built this

I needed to write a publication-grade document, and my only real option was spending months learning LaTeX markup before I could even start writing. Instead of burning months learning a new markup language just to format a document, I built this app.

Monolith Workbench lets you edit directly on a single paginated canvas that matches real TeX Font Metrics and LaTeX PDF page geometry in real time. For standard writing and layout, you get the output quality of LaTeX without having to write raw markup or wait on compile cycles. When you need full raw markup control, the LaTeX block button acts as an escape hatch into the entire LaTeX ecosystem, which runs through standard compilation.

How it works

The app runs on a modular stack with custom PySide6 components, tying together a project manager, a local LaTeX compiler, and a PDF viewer over a fast rendering engine. Edits on the canvas match exact PDF geometry, and exported PDFs match the canvas layout.

What you need

Windows or Linux, Python 3.14 and a TeX distribution in your PATH. It has been checked on Windows 11 with MiKTeX and on Ubuntu with TeX Live.

Windows setup

Install Python 3.14 and MiKTeX. MiKTeX needs these packages: lm, lm-math, amsmath, amsfonts, mathtools, geometry, graphics, xcolor, pgf, eso-pic, zref, ulem, fancybox, hyperref, fontspec, unicode-math, preview, url, natbib and tex-gyre. You can install any that are missing from MiKTeX Console. If MiKTeX says a package is unknown, run this first:

    miktex packages update-package-database

Then get the app and run it:

    git clone https://github.com/floridaboy9127-create/Monolith-Workbench.git
    cd Monolith-Workbench
    py -3.14 -m pip install -r requirements.txt
    py -3.14 -m monolith_qt.app

If you do not have Git, use the green Code button to download the ZIP instead.

Linux setup

These commands are for Ubuntu. Install Python 3.14, then the system packages:

    sudo apt install texlive-xetex lmodern tex-gyre texlive-plain-generic libportaudio2 libxcb-cursor0

Then get the app and run it:

    git clone https://github.com/floridaboy9127-create/Monolith-Workbench.git
    cd Monolith-Workbench
    python3.14 -m venv .venv
    .venv/bin/python -m pip install -r requirements.txt
    .venv/bin/python -m monolith_qt.app

If the venv step fails, install python3.14-venv.

Extra fonts

Latin Modern comes with TeX. To use the other fonts in the font menu, install them as system fonts. On Windows, get TeX Gyre from https://ctan.org/pkg/tex-gyre and Computer Modern from https://ctan.org/pkg/cm-unicode. On Ubuntu:

    sudo apt install fonts-texgyre fonts-cmu

STIX Two Text comes from https://github.com/stipub/stixfonts on both systems. The fonts-stix package on Ubuntu is an older version and will not work.

Optional features

To pull text out of scanned PDFs, install Tesseract and make sure it is in your PATH (tesseract-ocr on Ubuntu). On Ubuntu, read aloud also needs speech-dispatcher, and saved research API keys need libsecret-tools.

Dictation downloads its speech model the first time you run the app. Importing a LaTeX project as compiled pages does not work when running from source.

Contributing

If you run into bugs, spot performance issues, or want to build out features, feel free to open an issue or submit a pull request.
