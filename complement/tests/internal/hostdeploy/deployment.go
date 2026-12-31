package hostdeploy

import (
	"net/http"

	"github.com/matrix-org/complement"
	"github.com/matrix-org/complement/client"
	"github.com/matrix-org/complement/config"
	"github.com/matrix-org/complement/ct"
	"github.com/matrix-org/complement/helpers"
	"github.com/matrix-org/gomatrixserverlib/spec"
)

// Compile-time check that we implement the whole interface
var _ complement.Deployment = (*SynapseDeployment)(nil)

type SynapseDeployment struct{}

func (d *SynapseDeployment) GetFullyQualifiedHomeserverName(t ct.TestLike, hsName string) spec.ServerName {
	t.Helper()
	ct.Fatalf(t, "GetFullyQualifiedHomeserverName is not implemented for SynapseDeployment (%s)", hsName)
	return ""
}

func (d *SynapseDeployment) UnauthenticatedClient(t ct.TestLike, hsName string) *client.CSAPI {
	t.Helper()
	ct.Fatalf(t, "UnauthenticatedClient is not implemented for SynapseDeployment (%s)", hsName)
	return nil
}

func (d *SynapseDeployment) Register(t ct.TestLike, hsName string, opts helpers.RegistrationOpts) *client.CSAPI {
	t.Helper()
	ct.Fatalf(t, "Register is not implemented for SynapseDeployment (%s)", hsName)
	return nil
}

func (d *SynapseDeployment) Login(t ct.TestLike, hsName string, existing *client.CSAPI, opts helpers.LoginOpts) *client.CSAPI {
	t.Helper()
	ct.Fatalf(t, "Login is not implemented for SynapseDeployment (%s)", hsName)
	return nil
}

func (d *SynapseDeployment) AppServiceUser(t ct.TestLike, hsName, appServiceUserID string) *client.CSAPI {
	t.Helper()
	ct.Fatalf(t, "AppServiceUser is not implemented for SynapseDeployment (%s)", hsName)
	return nil
}

func (d *SynapseDeployment) Restart(t ct.TestLike) error {
	t.Helper()
	ct.Fatalf(t, "Restart is not implemented for SynapseDeployment")
	return nil
}

func (d *SynapseDeployment) StopServer(t ct.TestLike, hsName string) {
	t.Helper()
	ct.Fatalf(t, "StopServer is not implemented for SynapseDeployment (%s)", hsName)
}

func (d *SynapseDeployment) StartServer(t ct.TestLike, hsName string) {
	t.Helper()
	ct.Fatalf(t, "StartServer is not implemented for SynapseDeployment (%s)", hsName)
}

func (d *SynapseDeployment) PauseServer(t ct.TestLike, hsName string) {
	t.Helper()
	ct.Fatalf(t, "PauseServer is not implemented for SynapseDeployment (%s)", hsName)
}

func (d *SynapseDeployment) UnpauseServer(t ct.TestLike, hsName string) {
	t.Helper()
	ct.Fatalf(t, "UnpauseServer is not implemented for SynapseDeployment (%s)", hsName)
}

func (d *SynapseDeployment) ContainerID(t ct.TestLike, hsName string) string {
	t.Helper()
	ct.Fatalf(t, "ContainerID is not implemented for SynapseDeployment (%s)", hsName)
	return ""
}

func (d *SynapseDeployment) Destroy(t ct.TestLike) {
	t.Helper()
	ct.Fatalf(t, "Destroy is not implemented for SynapseDeployment")
}

// The remaining methods aren't given a `t`, so all we can do is panic.

func (d *SynapseDeployment) GetConfig() *config.Complement {
	panic("GetConfig is not implemented for SynapseDeployment")
}

func (d *SynapseDeployment) RoundTripper() http.RoundTripper {
	panic("RoundTripper is not implemented for SynapseDeployment")
}

func (d *SynapseDeployment) Network() string {
	panic("Network is not implemented for SynapseDeployment")
}
