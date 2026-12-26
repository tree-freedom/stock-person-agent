# 第三方依赖许可清单

> 更新于 2026-12-26。范围：随应用运行或打包发布的第三方开源依赖。
>
> - **Python 运行时依赖**：按 `pyproject.toml` 的运行依赖闭包生成（当前虚拟环境，Python 3.12），共 56 个包。
> - **前端生产依赖**：按 `frontend/package.json` 的 `dependencies` 生产闭包生成（pnpm lockfile 已安装版本），共 169 个包；`@types/*` 仅类型声明、不进入构建产物，未列出。
> - 仅开发、构建、测试期使用且不随应用分发的工具（pytest、ruff、eslint、vite、typescript 等）不在本清单范围内。
>
> 许可证标识取自各包发布元数据（Python `.dist-info/METADATA`、npm `package.json`），只对常见别名做规范化，复合表达式按原样保留。完整许可证正文与版权声明见各包内的 LICENSE 文件及其项目主页；前端构建产物已保留源码中已有的版权 / 许可注释（Vite `esbuild.legalComments: 'inline'`），没有源码注释的包以本清单为准。本项目自身以 MIT License 发布，见 [LICENSE](LICENSE)。

## 许可概览

- **Python（56）**：MIT 25 · BSD-3-Clause 16 · Apache-2.0 6 · MPL-2.0 1 · MIT-0 1 · ISC 1 · BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 1 · BSD-2-Clause AND Unlicense AND MIT 1 · MIT OR Apache-2.0 1 · MPL-2.0 AND MIT 1 · PSF-2.0 1 · BSD-3-Clause AND BSD-4-Clause 1
- **前端（169）**：MIT 165 · ISC 1 · Apache-2.0 1 · 0BSD 1 · BSD-3-Clause 1

## Python 运行时依赖

| 包 | 版本 | 许可证 | 项目主页 |
| --- | --- | --- | --- |
| `akshare` | 1.20.96 | MIT | <https://github.com/akfamily/akshare> |
| `annotated-doc` | 0.0.7 | MIT | <https://github.com/fastapi/annotated-doc> |
| `annotated-types` | 0.8.0 | MIT | <https://github.com/annotated-types/annotated-types> |
| `anyio` | 4.16.0 | MIT | <https://github.com/agronholm/anyio> |
| `APScheduler` | 3.11.4 | MIT | <https://github.com/agronholm/apscheduler> |
| `beautifulsoup4` | 4.15.0 | MIT | <https://www.crummy.com/software/BeautifulSoup/bs4/> |
| `certifi` | 2026.11.20 | MPL-2.0 | <https://github.com/certifi/python-certifi> |
| `cffi` | 2.1.1 | MIT-0 | <https://github.com/python-cffi/cffi> |
| `charset-normalizer` | 3.5.3 | MIT | <https://github.com/jawah/charset_normalizer> |
| `click` | 8.5.1 | BSD-3-Clause | <https://github.com/pallets/click/> |
| `curl_cffi` | 0.17.1 | MIT | <https://github.com/lexiforest/curl_cffi> |
| `et_xmlfile` | 2.0.0 | MIT | <https://foss.heptapod.net/openpyxl/et_xmlfile> |
| `fastapi` | 0.168.5 | MIT | <https://github.com/fastapi/fastapi> |
| `h11` | 0.16.0 | MIT | <https://github.com/python-hyper/h11> |
| `html5lib` | 1.1 | MIT | <https://github.com/html5lib/html5lib-python> |
| `httpcore` | 1.0.9 | BSD-3-Clause | <https://www.encode.io/httpcore/> |
| `httpcore2` | 2.18.2 | BSD-3-Clause | <https://github.com/pydantic/httpx2> |
| `httpx` | 0.29.0 | BSD-3-Clause | <https://github.com/encode/httpx> |
| `httpx2` | 2.18.2 | BSD-3-Clause | <https://github.com/pydantic/httpx2> |
| `idna` | 3.22 | BSD-3-Clause | <https://github.com/kjd/idna> |
| `jiter` | 0.21.0 | MIT | <https://pydantic.dev/docs/jiter/> |
| `lark-oapi` | 1.10.0 | MIT | <https://github.com/larksuite/oapi-sdk-python> |
| `lxml` | 6.2.1 | BSD-3-Clause | <https://lxml.de/> |
| `mini-racer` | 0.14.1 | ISC | <https://github.com/bpcreech/PyMiniRacer> |
| `numpy` | 2.5.5 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | <https://numpy.org> |
| `openai` | 3.76.1 | Apache-2.0 | <https://github.com/openai/openai-python> |
| `openpyxl` | 3.1.5 | MIT | <https://openpyxl.readthedocs.io> |
| `opentelemetry-api` | 1.46.2 | Apache-2.0 | <https://github.com/open-telemetry/opentelemetry-python/tree/main/opentelemetry-api> |
| `pandas` | 3.1.2 | BSD-3-Clause | <https://pandas.pydata.org> |
| `pycparser` | 3.12 | BSD-3-Clause | <https://github.com/eliben/pycparser> |
| `pycryptodome` | 4.8.0 | BSD-2-Clause AND Unlicense AND MIT | <https://www.pycryptodome.org> |
| `pydantic` | 2.14.4 | MIT | <https://github.com/pydantic/pydantic> |
| `pydantic_core` | 2.50.5 | MIT | <https://github.com/pydantic/pydantic> |
| `pypdf` | 7.4.2 | BSD-3-Clause | <https://github.com/py-pdf/pypdf> |
| `pypinyin` | 0.56.0 | MIT | <https://github.com/mozillazg/python-pinyin> |
| `python-dateutil` | 4.0.0 | BSD-3-Clause | <https://github.com/dateutil/dateutil> |
| `python-dotenv` | 1.2.5 | BSD-3-Clause | <https://github.com/theskumar/python-dotenv> |
| `python-multipart` | 0.0.37 | Apache-2.0 | <https://github.com/Kludex/python-multipart> |
| `requests` | 2.34.2 | Apache-2.0 | <https://github.com/psf/requests> |
| `requests-toolbelt` | 1.0.0 | Apache-2.0 | <https://toolbelt.readthedocs.io/> |
| `six` | 1.17.0 | MIT | <https://github.com/benjaminp/six> |
| `sniffio` | 1.3.1 | MIT OR Apache-2.0 | <https://github.com/python-trio/sniffio> |
| `soupsieve` | 4.1.6 | MIT | <https://github.com/facelessuser/soupsieve> |
| `SQLAlchemy` | 2.1.10 | MIT | <https://www.sqlalchemy.org> |
| `starlette` | 1.11.2 | BSD-3-Clause | <https://github.com/Kludex/starlette> |
| `tqdm` | 4.70.2 | MPL-2.0 AND MIT | <https://tqdm.github.io> |
| `truststore` | 0.10.5 | MIT | <https://github.com/sethmlarson/truststore> |
| `typing_extensions` | 4.16.0 | PSF-2.0 | <https://github.com/python/typing_extensions> |
| `typing-inspection` | 0.4.5 | MIT | <https://github.com/pydantic/typing-inspection> |
| `tzdata` | 2026.6 | Apache-2.0 | <https://github.com/python/tzdata> |
| `tzlocal` | 5.4.5 | MIT | <https://github.com/regebro/tzlocal> |
| `urllib3` | 2.8.1 | MIT | <https://github.com/urllib3/urllib3> |
| `uvicorn` | 0.58.0 | BSD-3-Clause | <https://uvicorn.dev/> |
| `webencodings` | 0.6.1 | BSD-3-Clause | <https://github.com/CourtBouillon/webencodings> |
| `websockets` | 15.0.1 | BSD-3-Clause | <https://github.com/python-websockets/websockets> |
| `xlrd` | 2.0.2 | BSD-3-Clause AND BSD-4-Clause | <http://www.python-excel.org/> |

## 前端生产依赖

| 包 | 版本 | 许可证 | 项目主页 |
| --- | --- | --- | --- |
| `@ant-design/colors` | 8.0.1 | MIT | <https://github.com/ant-design/ant-design-colors#readme> |
| `@ant-design/cssinjs` | 2.1.2 | MIT | <https://github.com/ant-design/cssinjs> |
| `@ant-design/cssinjs-utils` | 2.1.2 | MIT | <https://github.com/ant-design/cssinjs-util> |
| `@ant-design/fast-color` | 3.0.1 | MIT | <https://github.com/ant-design/fast-color> |
| `@ant-design/icons` | 6.3.2 | MIT | <https://github.com/ant-design/ant-design-icons/tree/master#readme> |
| `@ant-design/icons-svg` | 4.5.0 | MIT | <https://github.com/ant-design/ant-design-icons/> |
| `@ant-design/react-slick` | 2.0.0 | MIT | <https://react-slick.neostack.com> |
| `@babel/runtime` | 7.29.7 | MIT | <https://babel.dev/docs/en/next/babel-runtime> |
| `@babel/runtime` | 8.0.0 | MIT | <https://babel.dev/docs/en/next/babel-runtime> |
| `@emotion/hash` | 0.8.0 | MIT | <https://github.com/emotion-js/emotion/tree/master#readme> |
| `@emotion/unitless` | 0.7.5 | MIT | <https://github.com/emotion-js/emotion/tree/master#readme> |
| `@rc-component/async-validator` | 6.0.0 | MIT | <http://github.com/react-component/async-validator> |
| `@rc-component/cascader` | 1.17.0 | MIT | <https://github.com/react-component/cascader> |
| `@rc-component/checkbox` | 2.0.0 | MIT | <https://react-component.github.io/checkbox> |
| `@rc-component/collapse` | 1.2.0 | MIT | <http://github.com/react-component/collapse> |
| `@rc-component/color-picker` | 3.1.1 | MIT | <http://github.com/react-component/color-picker> |
| `@rc-component/context` | 2.0.2 | MIT | <http://github.com/react-component/context> |
| `@rc-component/dialog` | 1.10.0 | MIT | <http://github.com/react-component/dialog> |
| `@rc-component/drawer` | 1.4.2 | MIT | <https://github.com/react-component/drawer> |
| `@rc-component/dropdown` | 1.0.3 | MIT | <https://react-component.github.io/dropdown> |
| `@rc-component/form` | 1.8.5 | MIT | <https://github.com/react-component/field-form> |
| `@rc-component/image` | 1.9.0 | MIT | <http://github.com/react-component/image> |
| `@rc-component/input` | 1.3.1 | MIT | <https://github.com/react-component/input> |
| `@rc-component/input-number` | 1.6.2 | MIT | <https://github.com/react-component/input-number> |
| `@rc-component/mentions` | 1.10.0 | MIT | <http://github.com/react-component/mentions> |
| `@rc-component/menu` | 1.4.1 | MIT | <http://github.com/react-component/menu> |
| `@rc-component/mini-decimal` | 1.1.4 | MIT | <https://github.com/react-component/mini-decimal> |
| `@rc-component/motion` | 1.3.3 | MIT | <https://react-component.github.io/motion> |
| `@rc-component/mutate-observer` | 2.0.1 | MIT | <https://github.com/react-component/mutate-observer> |
| `@rc-component/notification` | 2.0.7 | MIT | <http://github.com/react-component/notification> |
| `@rc-component/overflow` | 1.0.1 | MIT | <https://react-component.github.io/overflow> |
| `@rc-component/pagination` | 1.4.0 | MIT | <https://react-component.github.io/pagination> |
| `@rc-component/picker` | 1.11.0 | MIT | <https://react-component.github.io/picker> |
| `@rc-component/portal` | 2.2.1 | MIT | <https://github.com/react-component/portal> |
| `@rc-component/progress` | 1.0.2 | MIT | <http://github.com/react-component/progress> |
| `@rc-component/qrcode` | 2.0.0 | MIT | <https://github.com/react-component/qrcode> |
| `@rc-component/rate` | 1.0.1 | MIT | <https://github.com/react-component/rate> |
| `@rc-component/resize-observer` | 1.1.2 | MIT | <https://react-component.github.io/resize-observer> |
| `@rc-component/segmented` | 1.3.0 | MIT | <https://react-component.github.io/segmented> |
| `@rc-component/select` | 1.8.2 | MIT | <http://github.com/react-component/select> |
| `@rc-component/slider` | 1.1.1 | MIT | <https://react-component.github.io/slider> |
| `@rc-component/steps` | 1.2.2 | MIT | <http://github.com/react-component/steps> |
| `@rc-component/switch` | 1.0.3 | MIT | <http://github.com/react-component/switch> |
| `@rc-component/table` | 1.10.4 | MIT | <https://react-component.github.io/table> |
| `@rc-component/tabs` | 1.11.0 | MIT | <http://github.com/react-component/tabs> |
| `@rc-component/tooltip` | 1.4.0 | MIT | <http://github.com/react-component/tooltip> |
| `@rc-component/tour` | 2.4.0 | MIT | <https://github.com/react-component/tour> |
| `@rc-component/tree` | 1.3.2 | MIT | <http://github.com/react-component/tree> |
| `@rc-component/tree-select` | 1.11.0 | MIT | <https://github.com/react-component/tree-select> |
| `@rc-component/trigger` | 3.10.1 | MIT | <https://react-component.github.io/trigger> |
| `@rc-component/upload` | 1.1.1 | MIT | <http://github.com/react-component/upload> |
| `@rc-component/util` | 1.12.0 | MIT | <https://react-component.github.io/util> |
| `@rc-component/virtual-list` | 1.4.0 | MIT | <https://react-component.github.io/virtual-list> |
| `@ungap/structured-clone` | 1.4.0 | ISC | <https://github.com/ungap/structured-clone#readme> |
| `antd` | 6.5.1 | MIT | <https://ant.design> |
| `bail` | 2.0.2 | MIT | <https://github.com/wooorm/bail#readme> |
| `ccount` | 2.0.1 | MIT | <https://github.com/wooorm/ccount#readme> |
| `character-entities` | 2.0.2 | MIT | <https://github.com/wooorm/character-entities#readme> |
| `character-entities-html4` | 2.1.0 | MIT | <https://github.com/wooorm/character-entities-html4#readme> |
| `character-entities-legacy` | 3.0.0 | MIT | <https://github.com/wooorm/character-entities-legacy#readme> |
| `character-reference-invalid` | 2.0.1 | MIT | <https://github.com/wooorm/character-reference-invalid#readme> |
| `clsx` | 2.1.1 | MIT | <https://github.com/lukeed/clsx#readme> |
| `comma-separated-tokens` | 2.0.3 | MIT | <https://github.com/wooorm/comma-separated-tokens#readme> |
| `compute-scroll-into-view` | 3.1.1 | MIT | <https://scroll-into-view.dev> |
| `cookie` | 1.1.1 | MIT | <https://github.com/jshttp/cookie#readme> |
| `csstype` | 3.2.3 | MIT | <https://github.com/frenic/csstype#readme> |
| `dayjs` | 1.11.21 | MIT | <https://day.js.org> |
| `debug` | 4.4.3 | MIT | <https://github.com/debug-js/debug#readme> |
| `decode-named-character-reference` | 1.3.0 | MIT | <https://github.com/wooorm/decode-named-character-reference#readme> |
| `dequal` | 2.0.3 | MIT | <https://github.com/lukeed/dequal#readme> |
| `devlop` | 1.1.0 | MIT | <https://github.com/wooorm/devlop#readme> |
| `echarts` | 6.1.0 | Apache-2.0 | <https://echarts.apache.org> |
| `escape-string-regexp` | 5.0.0 | MIT | <https://github.com/sindresorhus/escape-string-regexp#readme> |
| `estree-util-is-identifier-name` | 3.0.0 | MIT | <https://github.com/syntax-tree/estree-util-is-identifier-name#readme> |
| `extend` | 3.0.2 | MIT | <https://github.com/justmoon/node-extend#readme> |
| `hast-util-to-jsx-runtime` | 2.3.7 | MIT | <https://github.com/syntax-tree/hast-util-to-jsx-runtime#readme> |
| `hast-util-whitespace` | 3.0.0 | MIT | <https://github.com/syntax-tree/hast-util-whitespace#readme> |
| `html-url-attributes` | 3.0.1 | MIT | <https://github.com/rehypejs/rehype-minify/tree/main#readme> |
| `inline-style-parser` | 0.2.9 | MIT | <https://github.com/remarkablemark/inline-style-parser#readme> |
| `is-alphabetical` | 2.0.1 | MIT | <https://github.com/wooorm/is-alphabetical#readme> |
| `is-alphanumerical` | 2.0.1 | MIT | <https://github.com/wooorm/is-alphanumerical#readme> |
| `is-decimal` | 2.0.1 | MIT | <https://github.com/wooorm/is-decimal#readme> |
| `is-hexadecimal` | 2.0.1 | MIT | <https://github.com/wooorm/is-hexadecimal#readme> |
| `is-mobile` | 5.0.0 | MIT | <https://github.com/juliangruber/is-mobile> |
| `is-plain-obj` | 4.1.0 | MIT | <https://github.com/sindresorhus/is-plain-obj#readme> |
| `json2mq` | 0.2.0 | MIT | <https://github.com/akiran/json2mq> |
| `longest-streak` | 3.1.0 | MIT | <https://github.com/wooorm/longest-streak#readme> |
| `markdown-table` | 3.1.0 | MIT | <https://github.com/wooorm/markdown-table#readme> |
| `mdast-util-find-and-replace` | 3.0.5 | MIT | <https://github.com/syntax-tree/mdast-util-find-and-replace#readme> |
| `mdast-util-from-markdown` | 2.1.0 | MIT | <https://github.com/syntax-tree/mdast-util-from-markdown#readme> |
| `mdast-util-gfm` | 3.1.0 | MIT | <https://github.com/syntax-tree/mdast-util-gfm#readme> |
| `mdast-util-gfm-autolink-literal` | 2.1.2 | MIT | <https://github.com/syntax-tree/mdast-util-gfm-autolink-literal#readme> |
| `mdast-util-gfm-footnote` | 2.1.0 | MIT | <https://github.com/syntax-tree/mdast-util-gfm-footnote#readme> |
| `mdast-util-gfm-strikethrough` | 2.0.1 | MIT | <https://github.com/syntax-tree/mdast-util-gfm-strikethrough#readme> |
| `mdast-util-gfm-table` | 2.0.1 | MIT | <https://github.com/syntax-tree/mdast-util-gfm-table#readme> |
| `mdast-util-gfm-task-list-item` | 2.0.1 | MIT | <https://github.com/syntax-tree/mdast-util-gfm-task-list-item#readme> |
| `mdast-util-mdx-expression` | 2.0.1 | MIT | <https://github.com/syntax-tree/mdast-util-mdx-expression#readme> |
| `mdast-util-mdx-jsx` | 3.2.2 | MIT | <https://github.com/syntax-tree/mdast-util-mdx-jsx#readme> |
| `mdast-util-mdxjs-esm` | 2.0.1 | MIT | <https://github.com/syntax-tree/mdast-util-mdxjs-esm#readme> |
| `mdast-util-newline-to-break` | 2.0.0 | MIT | <https://github.com/syntax-tree/mdast-util-newline-to-break#readme> |
| `mdast-util-phrasing` | 4.1.0 | MIT | <https://github.com/syntax-tree/mdast-util-phrasing#readme> |
| `mdast-util-to-hast` | 13.2.2 | MIT | <https://github.com/syntax-tree/mdast-util-to-hast#readme> |
| `mdast-util-to-markdown` | 2.2.6 | MIT | <https://github.com/syntax-tree/mdast-util-to-markdown#readme> |
| `mdast-util-to-string` | 4.0.0 | MIT | <https://github.com/syntax-tree/mdast-util-to-string#readme> |
| `micromark` | 4.0.3 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-core-commonmark` | 2.0.4 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-extension-gfm` | 3.0.0 | MIT | <https://github.com/micromark/micromark-extension-gfm#readme> |
| `micromark-extension-gfm-autolink-literal` | 2.1.0 | MIT | <https://github.com/micromark/micromark-extension-gfm-autolink-literal#readme> |
| `micromark-extension-gfm-footnote` | 2.1.0 | MIT | <https://github.com/micromark/micromark-extension-gfm-footnote#readme> |
| `micromark-extension-gfm-strikethrough` | 2.1.0 | MIT | <https://github.com/micromark/micromark-extension-gfm-strikethrough#readme> |
| `micromark-extension-gfm-table` | 2.1.2 | MIT | <https://github.com/micromark/micromark-extension-gfm-table#readme> |
| `micromark-extension-gfm-tagfilter` | 2.0.0 | MIT | <https://github.com/micromark/micromark-extension-gfm-tagfilter#readme> |
| `micromark-extension-gfm-task-list-item` | 2.1.0 | MIT | <https://github.com/micromark/micromark-extension-gfm-task-list-item#readme> |
| `micromark-factory-destination` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-factory-label` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-factory-space` | 2.1.0 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-factory-title` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-factory-whitespace` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-character` | 2.1.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-chunked` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-classify-character` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-combine-extensions` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-decode-numeric-character-reference` | 2.0.2 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-decode-string` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-edit-map` | 1.0.0 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-encode` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-html-tag-name` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-normalize-identifier` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-resolve-all` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-sanitize-uri` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-subtokenize` | 2.1.0 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-symbol` | 2.0.1 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `micromark-util-types` | 2.0.3 | MIT | <https://github.com/micromark/micromark/tree/main#readme> |
| `ms` | 2.1.3 | MIT | <https://github.com/vercel/ms#readme> |
| `parse-entities` | 4.0.2 | MIT | <https://github.com/wooorm/parse-entities#readme> |
| `property-information` | 7.2.0 | MIT | <https://github.com/wooorm/property-information#readme> |
| `react` | 19.2.7 | MIT | <https://react.dev/> |
| `react-dom` | 19.2.7 | MIT | <https://react.dev/> |
| `react-is` | 19.2.7 | MIT | <https://react.dev/> |
| `react-markdown` | 10.1.0 | MIT | <https://github.com/remarkjs/react-markdown#readme> |
| `react-router` | 7.18.1 | MIT | <https://github.com/remix-run/react-router#readme> |
| `react-router-dom` | 7.18.1 | MIT | <https://github.com/remix-run/react-router#readme> |
| `remark-breaks` | 4.0.0 | MIT | <https://github.com/remarkjs/remark-breaks#readme> |
| `remark-gfm` | 4.0.1 | MIT | <https://github.com/remarkjs/remark-gfm#readme> |
| `remark-parse` | 11.0.0 | MIT | <https://remark.js.org> |
| `remark-rehype` | 11.1.2 | MIT | <https://github.com/remarkjs/remark-rehype#readme> |
| `remark-stringify` | 11.0.0 | MIT | <https://remark.js.org> |
| `scheduler` | 0.27.0 | MIT | <https://react.dev/> |
| `scroll-into-view-if-needed` | 3.1.0 | MIT | <https://scroll-into-view.dev> |
| `set-cookie-parser` | 2.7.2 | MIT | <https://github.com/nfriedly/set-cookie-parser> |
| `space-separated-tokens` | 2.0.2 | MIT | <https://github.com/wooorm/space-separated-tokens#readme> |
| `string-convert` | 0.2.1 | MIT | <https://github.com/akiran/string-convert#readme> |
| `stringify-entities` | 4.0.5 | MIT | <https://github.com/wooorm/stringify-entities#readme> |
| `style-to-object` | 2.0.2 | MIT | <https://github.com/remarkablemark/style-to-object#readme> |
| `stylis` | 4.4.0 | MIT | <https://github.com/thysultan/stylis.js> |
| `throttle-debounce` | 5.0.2 | MIT | <https://github.com/niksy/throttle-debounce#readme> |
| `trim-lines` | 3.0.1 | MIT | <https://github.com/wooorm/trim-lines#readme> |
| `trough` | 2.2.0 | MIT | <https://github.com/wooorm/trough#readme> |
| `tslib` | 2.3.0 | 0BSD | <https://www.typescriptlang.org/> |
| `unified` | 11.0.5 | MIT | <https://unifiedjs.com> |
| `unist-util-is` | 6.0.1 | MIT | <https://github.com/syntax-tree/unist-util-is#readme> |
| `unist-util-position` | 5.0.0 | MIT | <https://github.com/syntax-tree/unist-util-position#readme> |
| `unist-util-stringify-position` | 4.0.0 | MIT | <https://github.com/syntax-tree/unist-util-stringify-position#readme> |
| `unist-util-visit` | 5.2.0 | MIT | <https://github.com/syntax-tree/unist-util-visit#readme> |
| `unist-util-visit-parents` | 6.1.0 | MIT | <https://github.com/syntax-tree/unist-util-visit-parents#readme> |
| `vfile` | 6.0.3 | MIT | <https://github.com/vfile/vfile#readme> |
| `vfile-message` | 4.0.4 | MIT | <https://github.com/vfile/vfile-message#readme> |
| `zrender` | 6.1.0 | BSD-3-Clause | <https://github.com/ecomfe/zrender#readme> |
| `zwitch` | 2.0.4 | MIT | <https://github.com/wooorm/zwitch#readme> |

## 许可证文本

MIT、ISC、BSD-2-Clause、BSD-3-Clause、BSD-4-Clause、Apache-2.0、MPL-2.0、PSF-2.0、0BSD、Zlib、CC0-1.0、Unlicense 等许可证的完整正文可查 [SPDX License List](https://spdx.org/licenses/)；各包具体版权人与许可证全文保存在安装目录的包内：

- Python：`.venv/lib/python3.12/site-packages/<包名>-<版本>.dist-info/licenses/`
- 前端：`frontend/node_modules/.pnpm/<包名>@<版本>/node_modules/<包名>/LICENSE*`

升级依赖后请按同样口径更新本清单。
