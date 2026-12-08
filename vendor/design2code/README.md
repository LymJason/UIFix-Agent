# Design2Code evaluator source

The files under `Design2Code/` are the subset required by the evaluator, copied from the authors' [public repository](https://github.com/NoviScl/Design2Code). The code and dataset license notices are in `assets/` at the project root.

UI-Fixer stages a temporary copy to fix an upstream indentation error, surface screenshot failures, and set the project-local CLIP cache. It also restores the input HTML if repetition cleanup changes the body text, and rejects evaluations in which the reference or both predictions produce no text blocks. The five scoring calculations remain those of the upstream evaluator.
