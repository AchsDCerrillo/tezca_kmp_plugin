package com.acme.gym.feature.userprofile.domain.repository

import com.acme.gym.feature.userprofile.domain.model.Profile

interface ProfileRepository {
    suspend fun profile(): Profile?
}
