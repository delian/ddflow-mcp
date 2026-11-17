# `ddflow model list` and `ddflow model resolve`

Code: `ddflow/api/model_view.py`. It reuses the combination rule (`services/combine.py`, DRV-combine)
over the model catalog (`services/modelreg.py`, DRV-model-catalog: `ddflow/models/*.toml` plus the
git-ignored `.ddflow/local/models.toml`) and the lane endpoint module (`services/lanes/endpoint.py`)
for the provider block. It adds no registry and no precedence of its own.

```
ddflow model list [--family F]
ddflow model resolve --harness H --route R [--model M]
```

`list` prints the catalog's models (family, window, max output, with each fact's status) and routes
(class, kind, served model, local ones marked). It prints no address and no key name.

`resolve` answers one question: what would harness H, through route R, serving model M (default:
the route's served model), mean. It prints:

- the model, its vendor family, and how the name matched (listed row, family needle, or `unknown`:
  an unknown model never resolves to a neighbour by name);
- the cost class, read from every price the catalog states (input, output, cache read, cache write): `free` only when input and output are verified or documented zeros and the cache prices are verified too (`free for input and output only` when a cache price is not verified), `metered (USD per million tokens: ...)` when any verified price is nonzero, else `unknown`;
- the route's endpoint status (its kind and default served model are one fact, with a status, source and date, and a key name from an unverified endpoint is said to be so);
- the key: the route's variable NAME and whether it is set, and from which source (environment or key
  file). The value is never read out, printed or put in the JSON;
- `window`, `max_output`, `tool_call`, `streaming`, `concurrency` and the four prices, each with the
  layer that decided it (route, model, family), its status (`verified`, `documented`, `unverified`),
  the source and its date;
- the harness's private provider block: where the harness reads it, the facts recorded about it
  (custom provider support, `tool_calls_reliable`) and an example block. The example carries a
  placeholder for the address and `{env:NAME}` for the key; a harness with no such layout says so.

An `unverified` fact is never used as if it were verified: the field reads `not verified`, and
the unverified value is printed beside it as a lead (`lead` in the JSON). A `tool_call` that is not
proven is also what refuses a lane launch on that route.

Everything printed goes through the network redaction, as `ddflow model show` does. Exit 1 when the
harness or route is unknown (the refusal names the ones that exist) or the route names no served
model and `--model` is not given.

## Over MCP

No new tool: the actions `model_list` and `model_resolve` of the existing `ddflow_hooks` family,
with the arguments `family`, `harness`, `route` and `model`.

## Example prompts

"What would kilo with route lan-vllm and model qwen3-test mean: window, price, is tool calling
proven?" -> `ddflow model resolve --harness kilo --route lan-vllm --model qwen3-test`.
"Which deepseek models and routes does the catalog know?" -> `ddflow model list --family deepseek`.

## Configuration

None: the data is the catalog. Add a route, or correct a number, in `.ddflow/local/models.toml`
(a template is `ddflow/models/routes/local.example.toml`).
