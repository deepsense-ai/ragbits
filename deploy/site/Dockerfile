FROM nginx:stable-alpine
COPY nginx.conf /etc/nginx/nginx.conf
COPY public/ /srv/site/
USER nginx
EXPOSE 8080
ENTRYPOINT ["nginx", "-g", "daemon off;"]
