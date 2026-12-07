# CI ハードニング（未適用 / Issue #119）

> 🚧 この変更は **DSH の self-evolution ポリシーゲート** により、エージェントからの
> `.github/workflows/*.yml` 編集が拒否されたため未適用。以下は人間がレビューして
> 適用するための確定パッチ。適用後は CI が green であることを確認すること。

## 目的

1. workflow 全体を **最小権限**（`contents: read`）にする
2. tracked files の **秘密情報スキャン** を必須化する（`scripts/scan_secrets.py` は導入済み）

## パッチ

`.github/workflows/validate.yml`:

```diff
 on:
   pull_request:
   push:
     branches: [main]

+# Least privilege: every job only reads the repository. Add a job-level
+# `permissions:` block if a future job genuinely needs to write something.
+permissions:
+  contents: read
+
 jobs:
   catalog:
     runs-on: ubuntu-latest
     steps:
       - uses: actions/checkout@v7
+      - name: Secret scan (tracked files)
+        # stdlib-only tripwire: fails on AWS/GCP/GitHub tokens, private keys
+        # and password-bearing database URLs; matched values are masked.
+        run: python3 scripts/scan_secrets.py
       - uses: actions/setup-python@v7
         with:
           python-version: "3.12"
```

## 適用後の確認

```bash
git switch -c ci/hardening-119
# 上記パッチを適用
git commit -am "ci(security): validate.yml を最小権限化し secret scan を追加"
git push -u origin ci/hardening-119
gh pr create --base main
# Required Checks 4ジョブが green であることを確認してマージ
```

## 補足

- `scripts/scan_secrets.py` は既に main にあり、単体テスト
  （`tests/test_security_hardening.py`）で検出・非検出・マスクを固定済み。
- リポジトリ全体のスキャンは 715 ファイルで **0 findings**（2026-12-07 実測）。
- gitleaks 等の外部バイナリ導入は、ライセンス・供給網レビューが必要なため本パッチの対象外。
