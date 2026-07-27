// ponytail: runs during the community-server entrypoint's init phase (first
// boot only, after root user creation, before auth is enabled on final
// restart). Creates the user mongot uses to authenticate to mongod via gRPC.
db.getSiblingDB("admin").createUser({
  user: "mongotUser",
  pwd: "mongotpocpass123",
  roles: [{role: "searchCoordinator", db: "admin"}]
});
