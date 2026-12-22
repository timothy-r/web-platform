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

Open [BioSim4 Live](http://127.0.0.1:8080/). The BioSim service compiles the simulator using the
sibling checkout, then waits for **Start**. Each run uses `../biosim4/examples/live-viewer.ini`.

**Pause** waits for BioSim to finish the current step, then holds the simulation and its latest published frame.
**Resume** continues the same run.
**Step once** advances a paused run by one step and shows the resulting frame. It then pauses again,
or reports completion if that was the final step of the run.
**Stop** ends a running or paused run at a completed step and leaves that frame visible.
**Restart** asks BioSim to stop at a completed step and waits for it to exit before
starting a new run at generation zero. A paused run can stop at its current step.

BioSim publishes JPEGs under `.runtime/biosim/frames`. Nginx mounts that directory read-only
and serves `/frames/status.json`, the versioned JPEG it names, and `/frames/latest.jpg`.
Compose also keeps the simulator build and logs under `.runtime/biosim`.

Nginx proxies `GET /api/simulation` and `POST /api/simulation/{start,pause,resume,step,stop,restart,settings}` to the
control process inside the BioSim container. POST requests require `X-BioSim-Control: 1`.
The control process runs a single simulator child and its port stays inside the Compose network.
It sends Pause and Resume to BioSim over a private Unix socket inherited at launch.
The existing Start action also resumes a paused run.

Send a settings patch with the current `runId` from `/frames/status.json` and the Altruism values to change.
For example, the JSON body `{"runId":"<current run ID>","altruism":{"similarityThreshold":0.65}}` changes one field.
The other supported fields are `firstKinGeneration` and `passesPerSacrifice`. The control response reports
the scheduled revision and effective step in `settingsChange`. The frame status reports that revision
after the step completes. Edits apply to the current run.

To stop the simulation and keep its final frame available, run `docker compose stop biosim`.
To stop the local platform, run `docker compose down`.
