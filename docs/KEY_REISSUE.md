# VPN key reissue

The private subscription card offers reissue for active managed test credentials.
The customer confirms the change. The service replaces only that customer's
credential in the node's desired state, preserves the subscription expiry and
hides the configuration until the node acknowledges a fresh revision.

The fulfillment worker publishes the replacement configuration after ACK. A
stale confirmation or an access operation already in progress cannot start a
second reissue. The old credentials are removed for new connections after the
node applies the replacement. Existing streams have no immediate termination
guarantee. Download the replacement from **Моя подписка**.
