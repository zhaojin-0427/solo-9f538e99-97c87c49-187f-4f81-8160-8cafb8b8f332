FROM python:3.11-slim

WORKDIR /srv
# Pure standard library: no third-party packages needed.
COPY instrument/simulator.py /srv/simulator.py

EXPOSE 8080
CMD ["python", "-u", "simulator.py"]
