FROM postgres:17-bookworm
COPY postgres.conf /etc/postgresql/lab.conf
COPY entrypoint.sh /usr/local/bin/replica-entrypoint.sh
COPY healthcheck.sh /usr/local/bin/lab-healthcheck.sh
RUN sed -i 's/\r$//' /usr/local/bin/replica-entrypoint.sh \
    && sed -i 's/\r$//' /usr/local/bin/lab-healthcheck.sh \
    && chmod 755 /usr/local/bin/replica-entrypoint.sh /usr/local/bin/lab-healthcheck.sh \
    && mkdir -p /var/log/postgresql && chown postgres:postgres /var/log/postgresql
ENTRYPOINT ["replica-entrypoint.sh"]
CMD ["postgres", "-c", "config_file=/etc/postgresql/lab.conf"]

