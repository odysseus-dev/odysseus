# What Odysseus is built on

[`graph.json`](graph.json) records what Odysseus is built on: borrowed code, libraries, services, fonts, tools, models,
and data people gave. Each link goes from a project to something it uses, and says where that is written down.

Credit can be worked out from it, in more than one way. The file itself doesn't pay anyone or decide what anything is
worth.

```mermaid
flowchart LR
    O[Odysseus] --> C[opencode]
    O --> F[FastAPI]
    O --> M[the rest]
    O --> A[Ajax 9B]
    A --> Q[Qwen 3.5 9B]
    A --> T[the tools it was made with]
    A --> R[Ajax Router]
    R --> JC[Jeff]
    R --> J[Jeff base 0.8B] --> S[Qwen 3.5 0.8B]
    A -. "use not confirmed" .-> D[Data people shared]
```

It has the same shape as the [Deep Funding](https://github.com/deepfunding/dependency-graph) graph for Ethereum: a list
of nodes and a list of links, in one JSON file.

## Facts in the graph, opinions outside it

What uses what is a fact, so it goes in `graph.json`. How much each part matters is an opinion or a measurement, so it
goes in a separate file. Anyone can write one, and two people can disagree without touching the graph.

`used` is `true` when the evidence says the thing is used, or can be. It is `null` when nobody has confirmed it yet.
Until someone does, it gets no share and the script refuses weights for it.

## Work out shares

```bash
python scripts/attribution_graph.py                 # check the file, then split evenly
python scripts/attribution_graph.py opinions.json   # split by someone's weights or comparisons
python scripts/attribution_graph.py --people        # also add every commit author and co-author
```

Credit starts at Odysseus and flows down the links. A weight is the part of a project's credit that belongs to something
it is built on. Parts you don't name get nothing, and what is left stays with the project. This one, with made-up
numbers, gives Ajax 20% of the credit and passes half of that on to Qwen:

```json
{
  "https://github.com/odysseus-dev/odysseus": {"https://huggingface.co/pewdsiepie/Ajax-9B": 0.2},
  "https://huggingface.co/pewdsiepie/Ajax-9B": {"https://huggingface.co/Qwen/Qwen3.5-9B": 0.5}
}
```

A project your file doesn't mention keeps half and splits the other half evenly. That is only a starting point.

To give the people who wrote Odysseus a share, run it with `--people` and name them as `git:` plus their name in the git
history, for example `"git:Sam": 0.1`.

## Ways to measure what each part is worth

Nobody can say that a library is worth 1.3% of Odysseus. Comparing two things is easier, so the file can also be a list
of comparisons. This one (made up) says that FastAPI mattered three times as much to Odysseus as Inter:

```json
[
  {
    "for": "https://github.com/odysseus-dev/odysseus",
    "a": "https://pypi.org/project/fastapi/",
    "b": "https://github.com/rsms/inter",
    "times": 3
  }
]
```

A comparison only moves credit between the things compared. To combine several people, put their comparisons in one
list. When they disagree, the script takes the ratios that fit all the answers best. Comparisons don't cover people, and
a project still keeps half; to change either, use weights. The number can come from two places:

- **Someone who knows both parts.** This is how Deep Funding's jurors do it. It is quick, and it is only as good as the
  people asked.
- **A test without the part.** Take one part away and measure how much worse the result gets. Do the same for the other
  part. `times` is the first drop divided by the second. This only works when both drops are above zero.

The [Ajax page](https://huggingface.co/pewdsiepie/Ajax-9B) already shows what such a test looks like. It lists the same
base model in another app, then in Odysseus, and then the finished Ajax:

| Test | Base in OpenClaw | Base in Odysseus | Ajax | Odysseus instead of OpenClaw | Ajax instead of the base |
|---|---|---|---|---|---|
| GAIA | 26.2 | 39.7 | 54.7 | 13.5 | 15.0 |
| BrowseComp | 8.0 | 13.0 | 31.0 | 5.0 | 18.0 |
| WideSearch | 32.3 | 44.3 | 51.3 | 12.0 | 7.0 |

It also shows the limit. On BrowseComp the step to Ajax added more than three times as much as the step to Odysseus, and
on WideSearch it added less. So the answer depends on what you test. (This shows the method only. The page doesn't say
whether the base runs used the tool router, and neither step is a part in the graph.)

Taking parts away also says little when two parts are both essential, because everything breaks either way, or when one
can stand in for the other, because nothing seems to change.

## Add something

Add a node and a link to it. Anything with a public link can be a node: a library, a dataset, a bug report, a pull
request.

| Field | What goes in it |
|---|---|
| `id` | its public link |
| `name`, `kind` | what to call it, and what it is (`library`, `model`, `data`, ...) |
| `source`, `target` | the project that uses it, and its `id` |
| `relation` | how it is used, in a few words |
| `used` | `true`, or `null` if nobody has confirmed it |
| `evidence` | a file in this repository or a link that shows it |
| `listed` | optional: the first day the credits, a dependency file or a model card named it |

**People are never added without asking.** Who wrote the code is already in the git history, so `--people` reads it from
there and saves nothing. If you shared data for Ajax and want your name here, say so in
[#2724](https://github.com/odysseus-dev/odysseus/discussions/2724). Names stay in the git history even if they are
removed later.

## What it doesn't tell you

- **The even split says nothing about worth.** It gives a font as much as a web framework.
- **It doesn't count commits or lines.** That would reward volume. Someone who writes a long list of comparisons also
  counts more than someone who writes one.
- **The dates say when something was listed, not when it was first used.** Bebas Neue arrived in October and was credited
  on 2026-12-31. The earliest date is 2026-05-31, when the public history starts. The script doesn't use the dates yet.
  Scoring that cares who came first should look up the first use.
- **Work that isn't code is missing.** Bug reports, reviews, testing and support can be added, but none are in yet.
- **It isn't complete.** Most packages go one level deep, so what they are built on is missing. API providers, most
  system packages and the Docker base image are left out. So is the code imported from PhotoCraft, because where it came
  from is still an open question ([#7108](https://github.com/odysseus-dev/odysseus/issues/7108)).
