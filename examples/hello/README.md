# Hello example

A one-page web app for trying Ezytech. Create a service with container port
`8080` and health path `/`, then build it from GitHub with the folder
`examples/hello`, or build and push it yourself:

```sh
docker build -t <your registry path>/hello:1 examples/hello
```
