# Web platform

Docker Compose runs the local services. Nginx serves the BioSim viewer and its latest frame.

Keep the three repositories together so Compose can find the source and UI:

```text
biosim4/
biosim-viewer/
web-platform/
```

From the platform repository, build the BioSim Docker image once and start the services:

```sh
docker build -t biosim4 ../biosim4
docker compose up
```

Open [BioSim4 Live](http://127.0.0.1:8080/). The first run compiles the simulator using the
sibling checkout. It runs with the settings in `../biosim4/examples/live-viewer.ini`.

BioSim publishes JPEGs under `.runtime/biosim/frames`. Nginx mounts that directory read-only
and serves `/frames/status.json`, the versioned JPEG it names, and `/frames/latest.jpg`. Compose also keeps the simulator build
and logs under `.runtime/biosim`.

To stop the simulation and keep its final frame available, run `docker compose stop biosim`.
To stop the local platform, run `docker compose down`.
