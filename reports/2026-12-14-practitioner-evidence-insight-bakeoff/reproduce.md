# Reproduce: Practitioner evidence for content, knowledge bases and AI agents

A new live run evaluates the method again: the web, the vendors' indexes and the models change, so its numbers will differ. These are the inputs and commands this run used.

| Input | sha256 |
| --- | --- |
| question set `practice-research-2026-12` | `2da51808920ff38ff64c3de7be54a2c956b5105fa1f1842c2016338942bac6db` |
| shared templates `_shared.json` | `506f2adc65a188081eb6329ba7de3f80c4780e922acba0a405e69969f69c79bb` |
| profile `brave.answers` | `858ebadea2a784d3215aa696a4f04383193da79378f6464d3e2c88a5dc0333ea` |
| profile `brave.search` | `ec96428e1d07afdd1af1c46105fd5b6220b081abf2b8ea77a130c0c95d019f7a` |
| profile `brave.search.split` | `07878d4d77e217b3e744306c73c6b0b9b21a35d917c12faf3af05acb84b76b2f` |
| profile `claude-native.research.cli` | `8d45ea6287a7c3fac249906006f876a50832b51841814c0b3ca60ed2119fcddb` |
| profile `claude-native.search` | `dc9f91a93000103409d5598871e47da30112601c0fb6ed5bcdf1a836e3cc1ac0` |
| profile `codex-native.research` | `fb40f5c2ed7e0d03225e34106dff0b5e7dca05ee92b0072b476ad5d71a920ad0` |
| profile `codex-native.search` | `3d021aab47919123fcc0f9fee17f0c74e2062b9080a218388e54cf7ff7b31156` |
| profile `exa.research.medium` | `4af6c959dbb7a1d9cd45003d04561a85c1407b9f3c89efdb0119e5ba367c6778` |
| profile `exa.search` | `80bc527984bc4ad61c5d872777fcdc4232061bec05f3ea4eb22bef1892a5ed1e` |
| profile `exa.search.deep` | `18b3a08c0d3ea8b8458af3dfaf52d4ddf05df3830027d11280525958d79f414d` |
| profile `firecrawl.research.structured` | `a2a270e7dcc23f48d9aa5037232b79a9029606dc4e19d2bbae28edcca3113184` |
| profile `firecrawl.search` | `8e8ae6d695e515c2cf41f05cdda58e07139cfa99c6eb42df515b89046c87bd4f` |
| profile `firecrawl.search.highlights` | `eef1019c19abd8485eb1724f11e23f1786b90789b7ef4f841c1e5747e8b9dd55` |
| profile `firecrawl.search.loop2` | `15f8aa1cf894c300cdd1d16e7b903d204aa07d66565600cbd8904c5604a26a5b` |
| profile `grok-native.research` | `da72df36b3f7d042696f361aee4e851bd721c009949a2321ea95cf74bc4b3425` |
| profile `grok-native.search` | `9721a27331b9391f9a081ee117d8df41d601f7027f75be15b2b97842d6dcbbe9` |
| profile `parallel.research.pro` | `e347356eb305b46d722511e8532cecf9c1b6c3bd73f7d8fffd1d3bd84c4aa48f` |
| profile `parallel.search` | `88308d01ed23b49ec569daa2ee71d3c899468937cb93d84db6f9d9f9cebfd885` |
| profile `parallel.search.fast` | `7ce93e8b5ea9ffeb4b4ea3b014f78b28e6d42aabd9361eed6578d14d6fbdd70c` |
| profile `perplexity.research` | `25667a04f6d8ee73cd367403c328ac6c843e5914ed0d257bfb30f3e4e1d39fb0` |
| profile `perplexity.search` | `7e817e31630bb738f2ace1e04eb7025aa9fa6728ca4bb1b285cc7f1c94a240cd` |
| profile `perplexity.search.context` | `b0c34be72bbdfb722775f9b67f4f610c0d0c4c02e8a40387b49571b5f141aeee` |
| profile `tavily.research.mini` | `bc249f62192e419e01866ad55e82b4337dd45297fb49f32e93a076804edf1cf1` |
| profile `tavily.search` | `710734f27f7dd41f21807dad61ec39058ca7063d713f233de82ff9f4fa0aa217` |
| profile `tavily.search.raw` | `a676f6ea1b4df4ac6b8e3976dc0b750ae005f85fa5f04505077272673b18cca8` |
| profile `tavily.search.split` | `9026321c3cbcc28d3048dc4c08550ffcbf60b4be6ee31c3b41112ffda60eb7f5` |

```sh
sew insight run --set practice-research-2026-12 --arms brave.answers,brave.search,brave.search.split,claude-native.research.cli,claude-native.search,codex-native.research,codex-native.search,exa.research.medium,exa.search,exa.search.deep,firecrawl.research.structured,firecrawl.search,firecrawl.search.highlights,firecrawl.search.loop2,grok-native.research,grok-native.search,parallel.research.pro,parallel.search,parallel.search.fast,perplexity.research,perplexity.search,perplexity.search.context,tavily.research.mini,tavily.search,tavily.search.raw,tavily.search.split --extractor-model claude-sonnet-5-5 --harness-auth broker \
  --max-usd 16.38 --dry-run   # then again with SEW_HARNESS_LIVE=1
SEW_HARNESS_LIVE=1 sew insight grade --run RUN --extractor-model claude-sonnet-5-5 --judge-model claude-opus-5-5 --harness-auth broker --claude-broker-provider redacted-broker-provider --extraction extract-v2 --extract-mode per-result
sew insight report --run RUN
sew insight publish --run RUN --to reports/YYYY-MM-DD-SLUG/
```

Keys come from `SEW_*_API_KEY` variables or `*_API_KEY_REF` references; none are stored here.
