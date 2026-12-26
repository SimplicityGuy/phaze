# NOTICE

phaze's own code is released under the [MIT License](LICENSE). The third-party components below are
not phaze's code and keep their own licences. This file records what each upstream licence file says,
where it was read, and which published phaze images contain the component. It is a factual record,
not legal advice, and it does not relicense anything.

Every statement below was read from the upstream file it cites on **2026-12-26**. Upstream can change
those files, so the SHA-256 of each file as fetched is recorded next to it.

## Published images

The `docker-publish.yml` workflow publishes three images to the GitHub Container Registry. The tags
come from its `docker/metadata-action` steps: `latest` on the default branch, `<version>` and
`<major>.<minor>` on release tags, plus branch and tag refs.

| Image | Built from | Platform | Contains Essentia | Contains the MTG models |
|---|---|---|---|---|
| `ghcr.io/simplicityguy/phaze:<tag>` (e.g. `:latest`, `:<version>`) | `Dockerfile` (`uv sync --frozen` installs the `essentia-tensorflow` wheel) | linux/amd64 | yes: the `essentia-tensorflow` wheel | no |
| `ghcr.io/simplicityguy/phaze:<tag>-arm64` (e.g. `:latest-arm64`, `:<version>-arm64`) | `Dockerfile.agent-arm64` (compiles Essentia from source) | linux/arm64 | yes: Essentia built from source | no |
| `ghcr.io/simplicityguy/phaze/job:<tag>` (e.g. `:latest`, `:<version>`) | `Dockerfile.job` (`FROM` the amd64 image above, adds no packages) | linux/amd64 | yes: inherited from the amd64 image | no |

No published image contains the MTG model files. `.dockerignore` is an allowlist that leaves the
`models/` directory out of every build context, `Dockerfile.agent-arm64` only creates an empty
`/models` mount point, and `Dockerfile.job` states that the weights are not baked in. The models are
fetched separately by `just download-models <dir>` and mounted read-only at run time.

## Essentia

Essentia is developed by the Music Technology Group (MTG), Universitat Pompeu Fabra. Source:
<https://github.com/MTG/essentia>.

### In the amd64 images: the `essentia-tensorflow` wheel

- **Version:** `essentia-tensorflow` `2.1b6.dev1438`, pinned in `uv.lock`.
- **Pinned build's source:** the wheel's own extension module (`essentia/_essentia.cpython-314-x86_64-linux-gnu.so`
  in the `manylinux2014_x86_64` wheel) embeds the build string `v2.1_beta5-1438-g8dbdc073`, the value
  `essentia.__version_git_sha__` returns, which names commit
  [`8dbdc0735c0dc54fc2c57e083883b4baba7bf272`](https://github.com/MTG/essentia/tree/8dbdc0735c0dc54fc2c57e083883b4baba7bf272).
- **Licence, as the wheel states it:**
  - `licenses/COPYING.txt` in the wheel's `.dist-info` is the GNU Affero General Public License,
    version 3. It is byte-identical to
    [`COPYING.txt` at that commit](https://github.com/MTG/essentia/blob/8dbdc0735c0dc54fc2c57e083883b4baba7bf272/COPYING.txt)
    (SHA-256 `857d4e8afe59718161905db0295c7e09d00674e0be844c2a0500465afbe06521`).
  - The wheel's `METADATA` declares `License-Expression: AGPL-3.0-only`
    ([PyPI release page](https://pypi.org/project/essentia-tensorflow/2.1b6.dev1438/)).
- **Also inside the wheel:** `essentia_tensorflow.libs/` bundles `libtensorflow-5bf37f83.so.2.5.0` and
  `libdrm-827b956f.so.2.4.0`. The wheel's `licenses/` folder carries only Essentia's `COPYING.txt` and
  `AUTHORS`. The licences of those two bundled libraries are **not covered by this file** (open question 3
  below).

### In the arm64 image: Essentia built from source

- **Version:** commit [`b9fa6cb674ca43dfb94d28d293aeda441c6745db`](https://github.com/MTG/essentia/tree/b9fa6cb674ca43dfb94d28d293aeda441c6745db),
  pinned as `ESSENTIA_SHA` in `Dockerfile.agent-arm64`. It is 7 commits after the wheel's commit above; those
  commits change `doc/sphinxdoc/demos.rst`, `doc/sphinxdoc/python_examples.rst` and
  `packaging/build_config.sh`, and not `COPYING.txt`.
- **Licence:** [`COPYING.txt` at that commit](https://github.com/MTG/essentia/blob/b9fa6cb674ca43dfb94d28d293aeda441c6745db/COPYING.txt)
  is the GNU Affero General Public License, version 3 (the same SHA-256 as above). The source file headers,
  for example [`src/essentia/essentia.cpp`](https://github.com/MTG/essentia/blob/b9fa6cb674ca43dfb94d28d293aeda441c6745db/src/essentia/essentia.cpp),
  say: "either version 3 of the License, or (at your option) any later version."

**Inconsistent upstream (open question 2):** the wheel's `METADATA` says `AGPL-3.0-only`; the source file
headers say version 3 "or (at your option) any later version". Both are quoted here as found.

## MTG Essentia models

`just download-models <dir>` (`src/phaze/scripts/download_models.py`) fetches 34 models, 68 files (a `.pb`
graph and a `.json` metadata file each), from MTG's model server <https://essentia.upf.edu/models/>:

| Models | Count | Upstream directory | `version` / `release_date` in each `.json` |
|---|---|---|---|
| `mood_acoustic`, `mood_electronic`, `mood_aggressive`, `mood_relaxed`, `mood_happy`, `mood_sad`, `mood_party`, `danceability`, `gender`, `tonal_atonal`: `-musicnn-msd-2`, `-musicnn-mtt-2` | 20 | `classifiers/<family>/` | `1` / `2020-07-07` |
| `voice_instrumental-musicnn-mtt-2` | 1 | `classifiers/voice_instrumental/` | `1` / `2020-07-07` |
| `voice_instrumental-musicnn-msd-1` | 1 | `classifiers/voice_instrumental/` | `1` / `2020-03-31` |
| the same 11 families: `-vggish-audioset-1` | 11 | `classifiers/<family>/` | `1` / `2020-03-31` |
| `discogs-effnet-bs64-1` | 1 | `music-style-classification/discogs-effnet/` | `1` / `2022-02-17` |

**None of the 34 `.json` files has a licence field.** The licence statements come from two directory-wide
files on the same server:

- [`models/LICENSE`](https://essentia.upf.edu/models/LICENSE)
  (SHA-256 `f0c076094cc08acb265ea3304ec522cf331917d19bdd271ed69f10ef174f3ea4`) opens: "This licensing file
  applies to all model files hosted in this directory." It says the model files are "copyrighted by
  Universitat Pompeu Fabra 2019-2021 and distributed under the following license: Creative Commons
  Attribution-NonCommercial-NoDerivatives 4.0". The full licence text appended below it is headed
  "Attribution-NonCommercial-NoDerivatives 4.0 International Public License". Its "All legal details"
  link, however, is `http://creativecommons.org/licenses/by-nc-sa/4.0/legalcode` (NonCommercial-ShareAlike).
  It adds: "For a commercial use, the models are also available under proprietary license upon request
  (https://www.upf.edu/web/mtg/contact)."
- [`models/README.md`](https://essentia.upf.edu/models/README.md)
  (SHA-256 `d94545ed53390189b34b6b92ac521747e15e0ffd961b8f01b970f92e17606198`) says: "All the models
  created by the MTG are licensed under CC BY-NC-SA 4.0 (https://creativecommons.org/licenses/by-nc-sa/4.0/)
  and are also available under proprietary license upon request (https://www.upf.edu/web/mtg/contact)."

**Inconsistent upstream (open question 1):** the `LICENSE` heading and appended text say
NonCommercial-NoDerivatives (CC BY-NC-ND 4.0); its own link and the `README.md` say NonCommercial-ShareAlike
(CC BY-NC-SA 4.0). Both name NonCommercial terms, and both offer a proprietary licence for commercial use on
request.

`models/LICENSE` also lists the works some models were derived from, with their licences. For the
architectures phaze uses:

- "Models with VGGish and YAMNet architecture are derived from work licensed under the Apache 2.0 license
  terms", Google's AudioSet models, <https://github.com/tensorflow/models/tree/master/research/audioset>.
- "Models with MusiCNN or VGG architecture are derived from work licensed under the ISC license terms",
  copyright Music Technology Group, Universitat Pompeu Fabra 2019; the ISC text is reproduced in that file.
- The file names no upstream work for the EffNet architecture.

## Open questions

These are recorded for the operator and are not resolved here.

1. The MTG models' `LICENSE` file names CC BY-NC-ND 4.0 in its heading and text but links CC BY-NC-SA 4.0,
   and `README.md` says CC BY-NC-SA 4.0. Which one MTG intends.
2. Essentia's wheel metadata says `AGPL-3.0-only`; its source headers say AGPL version 3 or any later version.
3. The amd64 wheel bundles `libtensorflow` (file version 2.5.0) and `libdrm`, whose licence texts the
   wheel does not ship. This file does not cover them.
