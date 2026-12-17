FROM nginx:stable-alpine AS server
COPY nginx.conf /etc/nginx/nginx.conf
USER nginx
EXPOSE 8080
ENTRYPOINT ["nginx", "-g", "daemon off;"]

FROM server AS bundled
COPY public/ /srv/site/
