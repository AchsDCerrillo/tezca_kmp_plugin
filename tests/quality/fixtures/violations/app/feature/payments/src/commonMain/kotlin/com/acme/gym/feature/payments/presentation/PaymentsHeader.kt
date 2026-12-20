package com.acme.gym.feature.payments.presentation

import com.acme.gym.feature.userprofile.domain.model.Profile

internal fun header(profile: Profile): String = profile.name
