# Changelog

## [2.0.2](https://github.com/kyleswiger/aws-reusable-workflows/compare/v2.0.1...v2.0.2) (2027-01-01)


### Bug Fixes

* do not let the agent call an unrun test verified ([#23](https://github.com/kyleswiger/aws-reusable-workflows/issues/23)) ([04a3b67](https://github.com/kyleswiger/aws-reusable-workflows/commit/04a3b675661580f074dbff986543467ca125d1d5))

## [2.0.1](https://github.com/kyleswiger/aws-reusable-workflows/compare/v2.0.0...v2.0.1) (2027-01-01)


### Bug Fixes

* let the implement lane finish: absolute rules, clean verify environment ([#21](https://github.com/kyleswiger/aws-reusable-workflows/issues/21)) ([e35c52e](https://github.com/kyleswiger/aws-reusable-workflows/commit/e35c52ee31f380a7314031529f43ffd1b88129fd))

## [2.0.0](https://github.com/kyleswiger/aws-reusable-workflows/compare/v1.2.3...v2.0.0) (2027-01-01)


### ⚠ BREAKING CHANGES

* claude-implement callers must drop id-token: write, pass secrets by name and call @v2. v1 was never run in any repository.

### Features

* factory v2, split implement lane and reusable groomer ([#19](https://github.com/kyleswiger/aws-reusable-workflows/issues/19)) ([da8d2ba](https://github.com/kyleswiger/aws-reusable-workflows/commit/da8d2ba1ab2c4e601f596c45dff00bef6e7ec504))

## [1.2.3](https://github.com/kyleswiger/aws-reusable-workflows/compare/v1.2.2...v1.2.3) (2026-12-25)


### Bug Fixes

* **ci:** let the Claude review run on Dependabot PRs ([#17](https://github.com/kyleswiger/aws-reusable-workflows/issues/17)) ([059ac03](https://github.com/kyleswiger/aws-reusable-workflows/commit/059ac03cc0f09a4f186140ac277de4b3e0ab93b0))

## [1.2.2](https://github.com/kyleswiger/aws-reusable-workflows/compare/v1.2.1...v1.2.2) (2026-12-20)


### Bug Fixes

* implement-lane guardrails, pinned flyctl action, preview sweeper ([#13](https://github.com/kyleswiger/aws-reusable-workflows/issues/13)) ([4338caa](https://github.com/kyleswiger/aws-reusable-workflows/commit/4338caa39be7ccc7a5c30847094436b0e9c87d74))

## [1.2.1](https://github.com/kyleswiger/aws-reusable-workflows/compare/v1.2.0...v1.2.1) (2026-11-10)


### Bug Fixes

* **preview:** grant lambda:InvokeFunction for public Function URLs ([#10](https://github.com/kyleswiger/aws-reusable-workflows/issues/10)) ([9af1839](https://github.com/kyleswiger/aws-reusable-workflows/commit/9af18394dd7008af43a5fc07ed7253452202340c))

## [1.2.0](https://github.com/kyleswiger/aws-reusable-workflows/compare/v1.1.0...v1.2.0) (2026-10-29)


### Features

* claude-implement reusable workflow + agent-task issue form ([#9](https://github.com/kyleswiger/aws-reusable-workflows/issues/9)) ([bdf43ae](https://github.com/kyleswiger/aws-reusable-workflows/commit/bdf43ae546d4688e283a2d59e85becef419dda37))

## [1.1.0](https://github.com/kyleswiger/aws-reusable-workflows/compare/v1.0.1...v1.1.0) (2026-09-21)


### Features

* Elixir/BEAM CI, fly.io and ECS deploy workflows ([#7](https://github.com/kyleswiger/aws-reusable-workflows/issues/7)) ([8f34825](https://github.com/kyleswiger/aws-reusable-workflows/commit/8f34825870a445ed73166130399d54b0bf96fec5))

## [1.0.1](https://github.com/kyleswiger/aws-reusable-workflows/compare/v1.0.0...v1.0.1) (2026-08-13)


### Bug Fixes

* fetch tags before updating floating major tag ([#5](https://github.com/kyleswiger/aws-reusable-workflows/issues/5)) ([74480d3](https://github.com/kyleswiger/aws-reusable-workflows/commit/74480d3292540ba8dea7159f242a7ed1b0b13b17))

## 1.0.0 (2026-08-13)


### Features

* add reusable workflows and agent configs ([352ad58](https://github.com/kyleswiger/aws-reusable-workflows/commit/352ad5818d9385cbd976dffbe3f1774c6d46641f))
* initial reusable workflows ([f983601](https://github.com/kyleswiger/aws-reusable-workflows/commit/f98360140f9cd1155dcc323444d4f89ec89be258))
* lambda-environment-ssm-path input — Terraform-owned preview env ([4e64923](https://github.com/kyleswiger/aws-reusable-workflows/commit/4e6492384260b81983451e76686bd7986b0c660f))
* preview-deploy/preview-cleanup — real per-PR preview environments ([8e4f146](https://github.com/kyleswiger/aws-reusable-workflows/commit/8e4f14623ace02932b1ad19a6e512038e24d7a4e))
* preview-deploy/preview-cleanup — real per-PR preview environments ([0bba119](https://github.com/kyleswiger/aws-reusable-workflows/commit/0bba119d1695a04bf6786a1cd601b9281e75c741))


### Bug Fixes

* **preview:** guard non-PR triggers; make Function URL permission idempotent ([70f4659](https://github.com/kyleswiger/aws-reusable-workflows/commit/70f4659bb4034786bf6c081a6593e20ffd690813))
