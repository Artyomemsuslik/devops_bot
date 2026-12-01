FROM postgres:17-bookworm
COPY postgres.conf /etc/postgresql/lab.conf
COPY init-primary.sh /docker-entrypoint-initdb.d/10-primary.sh
COPY healthcheck.sh /usr/local/bin/lab-healthcheck.sh
RUN sed -i 's/\r$//' /docker-entrypoint-initdb.d/10-primary.sh \
    && sed -i 's/\r$//' /usr/local/bin/lab-healthcheck.sh \
    && chmod 755 /docker-entrypoint-initdb.d/10-primary.sh /usr/local/bin/lab-healthcheck.sh \
    && mkdir -p /var/log/postgresql && chown postgres:postgres /var/log/postgresql
CMD ["postgres", "-c", "config_file=/etc/postgresql/lab.conf"]

