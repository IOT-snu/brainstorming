"""
Assemble the course-format report (CSD457 structure) from the paper's section files.
Run from paper/:  python3 make_report.py   then compile G04_report.tex.
Writes report/body.tex. Hand-written parts live in report/r_*.tex.
"""
import re

def rd(p):
    return open(p).read()

def cut(s, start, end=None):
    i = s.index(start)
    j = s.index(end, i) if end else len(s)
    return s[i:j]

def demote(s):
    s = re.sub(r"\\subsection\{", r"\\subsubsection{", s)
    return s

def strip_section(s):
    return re.sub(r"\\section\{[^}]*\}(\\label\{[^}]*\})?\n", "", s, count=1)

intro = rd("intro.tex")
bg = rd("x_background.tex")
setup = rd("setup.tex")
ev = rd("eval.tex")
disc = rd("discussion.tex")
concl = rd("conclusion.tex")

def para(s, head):          # one bold-headed paragraph of discussion.tex
    i = s.index(head)
    j = s.find("\n\n", i)
    return s[i:j if j > 0 else len(s)].strip() + "\n\n"

out = []
A = out.append

# ---------------------------------------------------------------- I. Introduction
A("\\input{fig_system.tex}\n\\section{Introduction}\\label{sec:intro}\n\\subsection{Background and Motivation}\n")
A(cut(intro, "\\section{Introduction}", "\\textbf{Our observation}").replace("\\section{Introduction}", ""))
A(demote(cut(bg, "\\subsection{Why IoT devices are attacked}", "\\subsection{Types of attack}")))
A("\\subsection{Why It Matters: Slow Poisoning in a Hospital Ward}\\label{sec:example}\n")
A(strip_section(rd("x_example.tex")))
A(rd("report/r_intro_mid.tex"))
A(strip_section(rd("x_rq.tex")).replace("\\textbf{RQ1.}", "\\textbf{RQ1.}", 1))
A("\\subsection{Proposed Solution}\n")
A(cut(intro, "\\textbf{Our observation}", "\\textbf{Contributions.}"))
A("\\subsection{Contributions}\n")
A(cut(intro, "\\begin{itemize}"))
A(rd("report/r_intro_struct.tex"))

# ---------------------------------------------------------------- II. Literature review
A("\\section{Literature Review}\\label{sec:related}\n\\subsection{Background}\\label{sec:background}\n")
A(demote(cut(bg, "\\subsection{What is an attack?}", "\\subsection{Why IoT devices are attacked}")))
A(demote(cut(bg, "\\subsection{Types of attack}")))
A(rd("report/r_lit.tex"))
A(rd("report/r_gaps.tex"))
A(cut(rd("x_baselines.tex"), "\\begin{table*}", "\\textbf{The rules compared.}"))

# ---------------------------------------------------------------- III. Method
A("\\section{Proposed Solution and Methodology}\\label{sec:method}\n")
A(demote(rd("model.tex")).replace("\\section{System and Threat Model}", "\\subsection{System and Threat Model}"))
A("\\subsection{Overall Architecture}\nFigure~\\ref{fig:system} shows the architecture: every device runs its own detector "
  "and learning rule, and the devices exchange signed update proposals over ESP-NOW. Figure~\\ref{fig:flow} follows one "
  "learning cycle step by step, and Algorithm~\\ref{alg:foa} gives the pseudo-code.\n\n")
d = rd("design.tex").replace("\\input{table_params.tex}\n", "")
A(demote(d).replace("\\section{Fleet-Orthogonal Adaptation}", "\\subsection{The FOA Algorithm}"))
A(rd("x_notation.tex"))
A(demote(rd("theory.tex")).replace("\\section{Analysis}", "\\subsection{Guarantees}"))
A("\\subsection{Why These Design Choices}\\label{sec:journey}\n")
A(strip_section(rd("x_journey.tex")))

# ---------------------------------------------------------------- IV. Implementation and setup
A("\\section{Implementation and Experimental Setup}\\label{sec:setup}\n")
A(rd("report/r_tools.tex"))
A("\\subsection{Traffic, Drift and Attackers}\n")
A(cut(setup, "\\textbf{Traffic.}", "\\textbf{Fleet.}"))
A(cut(setup, "\\textbf{Honest drift.}", "\\textbf{Baselines.}"))
A("\\subsection{Baselines}\n")
A(cut(setup, "\\textbf{Baselines.}", "\\textbf{Metrics.}"))
A("\\subsection{Parameters}\nTable~\\ref{tab:params} lists every important setting and how it was set, and "
  "Table~\\ref{tab:notation} the symbols.\n\n\\input{table_params.tex}\n")
A("\\subsection{Metrics}\n")
A(cut(setup, "\\textbf{Metrics.}"))
A("\n" + cut(ev, "\\textbf{Protocol hygiene.}", "\\subsection{Liveness"))

# ---------------------------------------------------------------- V. Results and discussion
A("\\section{Results and Discussion}\\label{sec:eval}\n")
A(cut(ev, "We ask five questions.", "\\input{setup.tex}"))
A(cut(ev, "\\subsection{Liveness", "\\input{tables.tex}"))
A("\\input{tables.tex}\n\\input{x_compare.tex}\n\\input{eval_more.tex}\n\\input{cost.tex}\n")
A(demote(rd("hardware.tex")).replace("\\section{On Real Boards: a Failure and a Fix}", "\\subsection{Validation on Real Boards}"))
A("\\subsection{Discussion}\\label{sec:discussion}\n")
for h in ("\\textbf{The frontier cannot be escaped", "\\textbf{Spread is the attacker's lever.}", "\\textbf{Where FOA fits.}"):
    A(para(disc, h))

# ---------------------------------------------------------------- VI. Conclusion
A("\\section{Conclusion and Future Work}\\label{sec:concl}\n\\subsection{Conclusion}\n")
A(cut(concl, "A detector that learns on the device", "\\section*{Artifacts}"))
A("\\subsection{Limitations}\n")
for h in ("\\textbf{What is real and what is modelled.}", "\\textbf{When the fleet is the attacker.}",
          "\\textbf{Limits we measured.}", "\\textbf{Hardware.}"):
    A(para(disc, h))
A(rd("report/r_future.tex"))
A(cut(concl, "\\section*{Artifacts}"))

open("report/body.tex", "w").write("".join(out))
print("report/body.tex written")
