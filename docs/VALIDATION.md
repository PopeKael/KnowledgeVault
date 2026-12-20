# Validation

Run `python 00_System/privacy_check.py --staged` after staging reviewed framework changes. The checker examines the complete Git index. Run `python -m unittest discover -s 00_System -p "test_*.py"` for offline regression tests. Use a separate synthetic vault for integration tests. See the private acceptance report for the release candidate's actual evidence and remaining gates.

Pattern checks cannot detect all personal information or credentials. Review every change and use a dedicated secret scanner before publishing.
