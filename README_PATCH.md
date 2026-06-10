# DNA Storage Image/Text UI Patch v6

This patch updates the image/text Streamlit project.

Main v6 changes:
- Text Step 5 only runs reconstruction/decoding.
- Decoded text has been moved to Step 6 Validation.
- Step 6 shows Original input text and Decoded text side by side.
- Added word-level validation: word accuracy, word error rate, exact word matches, substitutions, deletions, insertions.
- Added downloadable word-level validation CSV.
- Keeps v5 fixes: unique download_button keys, one selected text method at a time, compact advanced settings, and four text methods.

Copy these files into your project and overwrite existing files:
- app.py
- config.py
- panels.py
- text_dna_unified_panel.py
- text_sparse_semantic_dna_streamlit.py

Run:
```bash
streamlit run app.py
```
