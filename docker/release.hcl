# The four release images, built together by scripts/release.py on the
# maintainer's release host. The script sets every variable below; building
# this file by hand is only useful for debugging it.
#
# worker-io is built FROM the worker target in the same graph, so it layers
# onto exactly the worker this run produced without that worker being pushed
# first. The compose files do the same through the worker_base context. The
# proton-helper target is linked the same way into api and worker-io, and the
# ffmpeg target into api and worker; bake builds a linked target without
# exporting it, so nothing is pushed for either.

variable "IMAGE_BASE" {
  default = "ghcr.io/valtora/nojoin"
}

variable "VERSION" {
  default = ""
}

# Full commit SHA the images are built from. release.yml refuses to sign an
# image whose revision label does not match the tag's commit.
variable "REVISION" {
  default = ""
}

# Commit time in RFC 3339. Paired with SOURCE_DATE_EPOCH in the environment,
# it keeps the image config identical between the scan build and the push
# build, which is what lets the script prove it pushed what it scanned.
variable "CREATED" {
  default = ""
}

function "release_tags" {
  params = [suffix]
  result = [
    "${IMAGE_BASE}${suffix}:${VERSION}",
    "${IMAGE_BASE}${suffix}:sha-${substr(REVISION, 0, 7)}",
  ]
}

group "default" {
  targets = ["api", "worker", "worker-io", "frontend"]
}

target "_release" {
  platforms = ["linux/amd64"]
  labels = {
    "org.opencontainers.image.created"     = CREATED
    "org.opencontainers.image.description" = "Open-source self-hosted meeting transcription software with diarisation and more."
    "org.opencontainers.image.licenses"    = "NOASSERTION"
    "org.opencontainers.image.revision"    = REVISION
    "org.opencontainers.image.source"      = "https://github.com/Valtora/Nojoin"
    "org.opencontainers.image.title"       = "Nojoin"
    "org.opencontainers.image.url"         = "https://github.com/Valtora/Nojoin"
    "org.opencontainers.image.version"     = VERSION
  }
}

# nojoin-proton, the Proton Calendar helper. api and worker-io each define a
# proton-helper stage so they build on their own; in a release both take this
# one build instead, through the named context of the same name.
target "proton-helper" {
  platforms  = ["linux/amd64"]
  context    = "."
  dockerfile = "docker/Dockerfile.api"
  target     = "proton-helper"
}

# FFmpeg, compiled from its pinned release (#1055). api and worker each define
# an ffmpeg stage so they build on their own; in a release both take this one
# build instead, and worker-io inherits it from worker.
target "ffmpeg" {
  platforms  = ["linux/amd64"]
  context    = "."
  dockerfile = "docker/Dockerfile.api"
  target     = "ffmpeg"
}

target "api" {
  inherits   = ["_release"]
  context    = "."
  dockerfile = "docker/Dockerfile.api"
  contexts = {
    "proton-helper" = "target:proton-helper"
    ffmpeg          = "target:ffmpeg"
  }
  args = {
    NOJOIN_SERVER_VERSION = VERSION
  }
  tags = release_tags("-api")
}

target "worker" {
  inherits   = ["_release"]
  context    = "."
  dockerfile = "docker/Dockerfile.worker"
  contexts = {
    ffmpeg = "target:ffmpeg"
  }
  tags = release_tags("-worker")
}

target "worker-io" {
  inherits   = ["_release"]
  context    = "."
  dockerfile = "docker/Dockerfile.worker-io"
  contexts = {
    worker_base     = "target:worker"
    "proton-helper" = "target:proton-helper"
  }
  args = {
    WORKER_BASE_IMAGE = "worker_base"
  }
  tags = release_tags("-worker-io")
}

target "frontend" {
  inherits   = ["_release"]
  context    = "frontend"
  dockerfile = "Dockerfile"
  args = {
    NEXT_PUBLIC_API_URL = "/api"
  }
  tags = release_tags("-frontend")
}
